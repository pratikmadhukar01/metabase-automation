"""The golden eval set (evals/cases.json) must cover every feature and be scorable, without calling Gemini.

Every case carries an "ideal" answer: the tool call (or plain reply) a perfect assistant would give. Here that answer
is replayed through the real agent loop and the eval fake Metabase, and the eval scorer must PASS it. So a case with a
wrong expectation, a fake that cannot run a feature, or a scorer bug fails here, not in a paid Gemini run.

When you add a feature (a new change kind, dashboard edit or propose_ tool), this file fails until cases.json has
cases for it.
"""

import importlib.util
import json
from pathlib import Path

import pytest

from app import changes
from app.ai import agent as agent_module
from app.ai import contexts, tools
from app.ai.agent import Turn
from app.changes.dashboard import EDIT_TYPES
from app.integrations import metabase as m
from tests.helpers import FakeModel

EVALS = Path(__file__).resolve().parents[1] / "evals"
_spec = importlib.util.spec_from_file_location("run_evals", EVALS / "run_evals.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)
F = R.F  # the eval fake Metabase
CASES = json.loads((EVALS / "cases.json").read_text(encoding="utf-8"))
QUERY_KEYS = {"metric", "column", "limit", "group_by_has", "group_unit", "measures_count", "metrics_have", "formula_has",
              "filter_on", "filter_value", "filter_op", "sort_by", "sort_direction", "joins_table"}  # fmt: skip


def ideal_calls(ideal):
    """The tool calls of an ideal answer: one ("tool") or several at once ("calls"). It may also have a "reply"."""
    if "tool" in ideal:
        return [{"tool": ideal["tool"], "args": ideal.get("args") or {}}]
    return [{"tool": x["tool"], "args": x.get("args") or {}} for x in ideal.get("calls", [])]


def alternatives(case):
    return case.get("expect_any") or [case["expect"]]


def wants_proposal(exp):
    return exp.get("outcome", "proposal") == "proposal"


def test_cases_are_well_formed():
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids)), "case ids must be unique"
    for c in CASES:
        assert {"id", "category", "message", "ideal"} <= set(c) and ("expect" in c) != ("expect_any" in c), c["id"]
        assert c["id"].split("-")[0] in c["category"] or c["category"] in ("guardrail", "help", "copy"), c["id"]
        for exp in alternatives(c):
            assert set(exp) <= R.EXPECT_KEYS, (c["id"], set(exp) - R.EXPECT_KEYS)
            for item in exp.get("items", []):
                assert set(item) <= R.ITEM_EXPECT_KEYS, (c["id"], set(item) - R.ITEM_EXPECT_KEYS)
            parts = [exp] + exp.get("items", [])
            for q in [x.get("query", {}) for x in parts] + [d for x in parts for d in x.get("dash_charts", [])]:
                assert set(q) <= QUERY_KEYS, (c["id"], set(q) - QUERY_KEYS)
        for call in ideal_calls(c["ideal"]):
            assert call["tool"] in tools.TOOLS, (c["id"], call["tool"])
        assert ideal_calls(c["ideal"]) or c["ideal"].get("reply"), c["id"]
        assert not ("tool" in c["ideal"] and "calls" in c["ideal"]), c["id"]


def test_every_feature_has_cases():
    """A new feature is not done until the golden set has cases for it."""
    kinds = {e.get("kind") for c in CASES for e in alternatives(c)}
    missing = (set(changes._PREVIEW) | {"change"}) - kinds
    assert not missing, f"no eval case expects these change kinds: {sorted(missing)}"
    edits = {e.get("edit_type") for c in CASES for e in alternatives(c)}
    assert not set(EDIT_TYPES) - edits, f"no eval case for dashboard edits: {sorted(set(EDIT_TYPES) - edits)}"
    assert "bundle" in kinds, "no eval case asks for several changes at once"
    used = {x["tool"] for c in CASES for x in ideal_calls(c["ideal"])}
    missing_tools = set(agent_module.PROPOSERS) - used
    assert not missing_tools, f"no eval case uses these tools: {sorted(missing_tools)}"
    for word in ("question", "no_change"):  # the assistant must also be tested on asking and refusing
        assert any(e.get("outcome") == word for c in CASES for e in alternatives(c))


def replay(case, version, monkeypatch, answer=None):
    monkeypatch.setattr(m, "mb", F.fake)
    ideal = answer or case["ideal"]
    calls = [{"name": x["tool"], "args": x["args"]} for x in ideal_calls(ideal)]
    if calls:  # Gemini may say something with the calls (e.g. ask about a part it cannot do)
        script = [Turn(calls=calls, text=ideal.get("reply")), Turn(text=ideal.get("reply") or "Done.")]
    else:
        script = [Turn(text=ideal["reply"])]
    model = FakeModel(script, judge=ideal.get("judge"), intent=ideal.get("intent"), replies=ideal.get("replies"))
    return R.run_case(model, case, version)


@pytest.mark.parametrize("version", sorted(contexts.VERSIONS))
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_the_ideal_answer_passes(case, version, monkeypatch):
    result = replay(case, version, monkeypatch)
    assert result["pass"], result["why"]


@pytest.mark.parametrize(
    "case", [c for c in CASES if all(wants_proposal(e) for e in alternatives(c))], ids=lambda c: c["id"]
)
def test_a_reply_without_a_change_fails_cases_that_need_one(case, monkeypatch):
    result = replay(case, "v2", monkeypatch, answer={"reply": "Sure, done."})
    assert not result["pass"]
