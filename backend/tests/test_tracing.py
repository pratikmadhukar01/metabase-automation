"""Traces to Phoenix (app/core/tracing.py): one trace per chat with its Gemini calls and tools, and scores from real
use (approved, undone, rejected, thumbs). Spans go to an in-memory exporter here; nothing is sent anywhere."""

import json
import time

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app.ai import agent as A
from app.ai import ideas
from app.ai.agent import Agent, Turn
from app.core import tracing
from tests.helpers import FakeModel

USAGE = {"input": 10_000, "output": 1_000, "cached": 4_000}


@pytest.fixture
def traced():
    spans, scores = InMemorySpanExporter(), []
    tracing.setup(exporter=spans, score_sink=scores.append)
    yield spans, scores
    tracing.shutdown()


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setattr(A, "_other_agents", {})

    def answer(*turns):
        model = FakeModel(list(turns))
        model.model = "gemini-3.5-flash-lite"  # the model name a model object carries
        monkeypatch.setattr(A, "_agent", Agent(model))

    return answer


def propose(chart_id=41, field="description", value="Monthly revenue"):
    return Turn(
        calls=[{"name": "propose_change", "args": {"chart_id": chart_id, "field": field, "new_value": value}}],
        usage=USAGE,
    )


def by_name(spans):
    out = {}
    for s in spans.get_finished_spans():
        out.setdefault(s.name, []).append(s)
    return out


def test_a_chat_is_one_trace_with_its_gemini_calls_tools_and_preview(svc, store, sales, alice, traced, gemini):
    spans, _ = traced
    gemini(Turn(calls=[{"name": "get_chart", "args": {"chart_id": 41}}], usage=USAGE), propose())
    out = svc.chat(alice, 4, "describe the revenue trend", A)

    s = by_name(spans)
    root = s["chat"][0]
    assert set(s) == {"chat", "gemini", "get_chart", "propose_change", "preview"} and len(s["gemini"]) == 2
    assert {x.context.trace_id for x in spans.get_finished_spans()} == {root.context.trace_id}  # one trace
    assert root.parent is None and all(x.parent.span_id == root.context.span_id for x in s["gemini"])
    first = s["gemini"][0].attributes
    assert first["openinference.span.kind"] == "LLM" and first["llm.model_name"] == "gemini-3.5-flash-lite"
    assert first["llm.token_count.prompt"] == 10_000 and first["llm.token_count.prompt_details.cache_read"] == 4_000
    assert first["llm.cost.total"] == pytest.approx(0.00442)
    assert "Monthly Revenue Trend" in first["input.value"]  # what Gemini saw: the whole context, for debugging
    tool = s["get_chart"][0].attributes
    assert tool["openinference.span.kind"] == "TOOL" and json.loads(tool["input.value"])["chart_id"] == 41

    a = root.attributes
    meta = json.loads(a["metadata"])
    assert a["openinference.span.kind"] == "AGENT" and a["input.value"] == "describe the revenue trend"
    assert a["user.id"] == "alice@example.test" and a["session.id"] == "alice@example.test / dashboard 4"
    assert meta["outcome"] == "proposal" and meta["proposal_id"] == out["proposal"]["id"] and meta["model_calls"] == 2
    assert "proposal" in a["tag.tags"] and a["llm.token_count.prompt"] == 20_000
    assert store.traces(1)[0]["trace_ref"] == format(root.context.trace_id, "032x")  # to score it later


def test_approve_undo_reject_and_thumbs_become_scores_on_the_chat_trace(svc, store, sales, alice, traced, gemini):
    _, scores = traced
    gemini(propose(), propose(field="name", value="Revenue by Month"))
    first = svc.chat(alice, 4, "add a description", A)
    ref = store.traces(1)[0]["trace_ref"]
    svc.approve(alice, first["proposal"]["id"])
    assert scores[-1] == {
        "trace_id": ref,
        "name": "outcome",
        "annotator_kind": "HUMAN",
        "result": {"label": "approved", "score": 1.0, "explanation": "chart"},
        "identifier": "",
    }
    svc.undo(alice, first["proposal"]["id"])
    assert (scores[-1]["name"], scores[-1]["result"]["label"], scores[-1]["result"]["score"]) == (
        "outcome",
        "undone",
        0.0,
    )

    second = svc.chat(alice, 4, "rename it", A)
    svc.reject(alice, second["proposal"]["id"])
    assert scores[-1]["result"]["label"] == "rejected" and scores[-1]["trace_id"] == store.traces(1)[0]["trace_ref"]

    svc.feedback(alice, first["trace_id"], -1, "wrong chart")
    assert scores[-1]["name"] == "user_feedback" and scores[-1]["trace_id"] == ref
    assert scores[-1]["result"] == {"label": "bad", "score": 0.0, "explanation": "wrong chart"}
    svc.feedback(alice, first["trace_id"], 0, None)
    assert scores[-1]["result"] == {"label": "cleared"}


def test_a_refused_tool_call_and_a_failed_chat_are_marked_failed(svc, store, sales, alice, traced, gemini, monkeypatch):
    spans, _ = traced
    gemini(propose(chart_id=999), Turn(text="I could not find that chart.", usage=USAGE))
    svc.chat(alice, 4, "describe chart 999", A)
    tool = by_name(spans)["propose_change"][0]
    assert tool.status.status_code == StatusCode.ERROR and "error" not in by_name(spans)["chat"][0].attributes

    class Busy:
        def start(self, *a):
            raise A.ModelQuota("429 quota")

    monkeypatch.setattr(A, "_agent", Agent(Busy()))
    spans.clear()
    svc.chat(alice, 4, "hi", A)
    root = by_name(spans)["chat"][0]
    assert root.status.status_code == StatusCode.ERROR and "quota" in root.status.description


def test_ideas_calls_are_traced_too(svc, store, alice, traced, monkeypatch):
    spans, _ = traced
    monkeypatch.setattr(
        "app.ai.ideas.ask_gemini",
        lambda model, text, names, *_: (
            ideas.clean_ideas(
                [{"title": "Top cities", "why": "Where sales come from", "prompt": "Show top cities"}], names
            ),
            dict(USAGE),
        ),
    )
    monkeypatch.setattr("app.ai.ideas.snapshot", lambda dashboard_id: ("data", "fp", {"dashcards": []}, {}))
    svc.make_ideas(alice, 4, FakeModel([]))
    span = by_name(spans)["ideas"][0]
    assert span.attributes["llm.token_count.completion"] == 1_000 and "Top cities" in span.attributes["output.value"]


def test_with_tracing_off_nothing_is_traced_and_chats_work_as_before(svc, store, sales, alice, gemini, monkeypatch):
    monkeypatch.delenv("PHOENIX_URL", raising=False)
    assert tracing.setup() is False and not tracing.enabled()
    gemini(propose())
    out = svc.chat(alice, 4, "add a description", A)
    svc.approve(alice, out["proposal"]["id"])
    assert store.traces(1)[0]["trace_ref"] is None
    tracing.score("abc", "outcome", "approved", 1.0)  # no Phoenix: ignored, never an error


def test_phoenix_down_never_slows_a_chat(svc, store, sales, alice, gemini):
    tracing.setup(url="http://127.0.0.1:9")  # nothing listens there
    try:
        gemini(propose())
        t0 = time.time()
        out = svc.chat(alice, 4, "add a description", A)
        svc.approve(alice, out["proposal"]["id"])
        for _ in range(2_000):  # more scores than the queue holds: the extra ones are dropped
            tracing.score("0" * 32, "outcome", "approved", 1.0)
        assert time.time() - t0 < 2 and store.traces(1)[0]["trace_ref"]
    finally:
        tracing.shutdown()
