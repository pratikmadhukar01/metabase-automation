"""The Usage page's numbers (app/services/metrics.py): task success, undo / reject, ask accuracy, cost per success,
P50 / P95, failures by type, fallback rate, unauthorized changes, split by change type."""

import pytest

from app.ai import agent as A
from app.ai.agent import Agent, Turn
from app.services import metrics
from tests.helpers import FakeModel

USAGE = {"input": 10_000, "output": 1_000, "cached": 0}
COST = 0.0055  # 10,000 input x $0.30 + 1,000 output x $2.50, per million (flash-lite)


# ---------------------------------------------------------------- reading the chat
def test_questions_bare_yeses_and_corrections_are_recognised():
    assert metrics.asks_question("Which chart do you mean?")
    assert metrics.asks_question("Do you want:\n1. Revenue\n2. Orders")
    assert not metrics.asks_question("Done. Compare Before and After.")
    assert metrics.asks_on_purpose("Here is my plan:\n1. Revenue by month\nShall I build it?")
    assert metrics.asks_on_purpose("Please confirm before I prepare this: this takes 3 charts off ... (yes / no)")
    for yes in ("yes", "Yes, go ahead.", "ok do it", "sure!", "sounds good", "yep please"):
        assert metrics.is_confirmation(yes), yes
    for not_yes in ("yes, revenue by city", "make it a bar chart", "", "yes but only for Pune last month please"):
        assert not metrics.is_confirmation(not_yes), not_yes
    for fix in ("no, I meant the pie chart", "Not that one", "wrong chart", "I said orders", "undo that"):
        assert metrics.is_correction(fix), fix
    assert not metrics.is_correction("now add a city filter")


def test_failures_are_grouped_by_type():
    assert [
        metrics.error_type(e)
        for e in ("quota: 429", "busy: 503", "timeout: slow", "Metabase: down", "not configured", "KeyError: x", None)
    ] == ["quota", "busy", "timeout", "metabase", "not set up", "other", "other"]


def turn(t, outcome, message="", reply="", status=None, user=1, dash=4, **extra):
    return dict(
        id=t,
        created_at=float(t),
        kind="chat",
        user_id=user,
        metabase_dashboard_id=dash,
        outcome=outcome,
        message=message,
        reply=reply,
        proposal_id=f"p{t}" if outcome == "proposal" else None,
        change_status=status,
        **extra,
    )


def test_asked_too_much_and_acted_too_soon_are_found_from_the_next_message():
    rows = [
        # asked, the user only said yes, then it acted: the question was not needed
        turn(0, "answer", "make it a bar", "Which chart do you mean?"),
        turn(60, "proposal", "yes", status="applied"),
        # a plan asks on purpose: its yes is not counted
        turn(200, "answer", "build a sales dashboard", "Here is my plan:\n1. Revenue\nShall I build it?"),
        turn(260, "proposal", "yes", status="applied"),
        # acted without asking, and the user rejected it
        turn(400, "proposal", "change the chart", status="rejected"),
        # acted without asking, then the next message corrected it
        turn(500, "proposal", "rename it", status="applied"),
        turn(560, "answer", "no, I meant the other chart", "Which one?"),
        # asked first, then acted and it was undone: the question was right, the undo is not "too soon"
        turn(700, "answer", "add a filter", "On which column?"),
        turn(760, "proposal", "city", status="undone"),
        # another user's chat never links to this one
        turn(770, "proposal", "yes", status="applied", user=2),
        # a "yes" 40 minutes later is a new conversation
        turn(800, "answer", "change colours", "Which chart?"),
        turn(800 + 40 * 60, "proposal", "yes", status="applied"),
    ]
    metrics.mark_turns(rows)
    flags = {r["id"]: (r["asked"], r["asked_too_much"], r["acted_too_soon"], r["corrected"]) for r in rows}
    assert flags[0] == (True, True, False, False)
    assert flags[200] == (False, False, False, False) and flags[260][2] is False
    assert flags[400] == (False, False, True, False)
    assert flags[500] == (False, False, True, True)
    assert flags[760][2] is False and flags[770][2] is False
    assert flags[800] == (True, False, False, False)


def row(t, **kw):
    base = dict(
        kind="chat", input_tokens=0, output_tokens=0, cached_tokens=0, cost_usd=0.01, latency_ms=1000,
        feedback=None, model_calls=1, route="default", error=None, approved_by=1,
    )  # fmt: skip
    base.update(
        turn(t, kw.pop("outcome", "answer"), **{k: kw.pop(k) for k in ("message", "reply", "status") if k in kw})
    )
    base.update(kw)
    return base


def test_group_numbers():
    rows = [
        row(1, outcome="proposal", status="applied", latency_ms=1000),
        row(2, outcome="proposal", status="applied", latency_ms=2000),
        row(3, outcome="proposal", status="undone", latency_ms=3000),
        row(4, outcome="proposal", status="rejected", latency_ms=4000),
        row(5, outcome="proposal", status="pending", latency_ms=5000),
        row(6, outcome="error", error="quota: 429", latency_ms=6000, route="fallback"),
        row(7, outcome="error", error="timeout: slow", latency_ms=20000),
        row(8, outcome="proposal", status="applied", approved_by=None, latency_ms=8000),  # never approved
    ]
    metrics.mark_turns(rows)
    g = metrics.group(rows)
    assert (g["proposals"], g["kept"], g["undone"], g["rejected"], g["pending"]) == (6, 3, 1, 1, 1)
    assert g["success_pct"] == 60.0  # 3 kept of 5 answered (the pending one is left out)
    assert g["undo_pct"] == 25.0 and g["reject_pct"] == 20.0
    assert g["cost_per_success_usd"] == pytest.approx(0.08 / 3, abs=1e-4)  # every chat's cost, per kept change
    assert (g["p50_seconds"], g["p95_seconds"]) == (4.0, 20.0)  # nearest rank: the 4th and the 8th of 8
    assert g["errors_by_type"] == {"quota": 1, "timeout": 1} and g["fallback_pct"] == 12.5
    assert g["unauthorized"] == 1


# ---------------------------------------------------------------- the Usage page, end to end
@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("ADMIN_USERS", "alice@example.test")
    monkeypatch.setattr(A, "_other_agents", {})
    return lambda *turns: monkeypatch.setattr(A, "_agent", Agent(FakeModel(list(turns))))


def propose(chart_id=41, field="description", value="Monthly revenue"):
    return Turn(
        calls=[{"name": "propose_change", "args": {"chart_id": chart_id, "field": field, "new_value": value}}],
        usage=USAGE,
    )


def test_usage_page_shows_success_undo_reject_ask_accuracy_and_safety(svc, store, sales, alice, gemini):
    gemini(
        Turn(text="Which chart do you mean: Total Revenue or Monthly Revenue Trend?", usage=USAGE),
        propose(),  # after a bare "yes": the question was not needed
        propose(field="name", value="Revenue by Month"),
        propose(field="description", value="Revenue per month"),
    )
    svc.chat(alice, 4, "describe the chart", A)
    kept = svc.chat(alice, 4, "yes", A)["proposal"]["id"]
    svc.approve(alice, kept)
    undone = svc.chat(alice, 4, "rename the revenue trend", A)["proposal"]["id"]
    svc.approve(alice, undone)
    svc.undo(alice, undone)
    rejected = svc.chat(alice, 4, "change its description", A)["proposal"]["id"]
    svc.reject(alice, rejected)

    m = svc.metrics(store.get_user(alice), days=1)
    T = m["total"]
    assert (T["chats"], T["proposals"], T["kept"], T["undone"], T["rejected"]) == (4, 3, 1, 1, 1)
    assert T["success_pct"] == 33.3 and T["undo_pct"] == 50.0 and T["reject_pct"] == 33.3  # 1 of 3 approved+rejected
    assert T["cost_per_success_usd"] == pytest.approx(4 * COST, abs=1e-4)
    assert (T["asked"], T["asked_too_much"], T["acted_too_soon"]) == (1, 1, 2)
    assert T["ask_accuracy_pct"] == 25.0  # 1 of 4 decisions (1 question + 3 changes) was right
    assert T["unauthorized"] == 0 and m["unauthorized"] == []
    assert [e["message"] for e in m["asked_too_much"]] == ["describe the chart"]
    assert {e["status"] for e in m["acted_too_soon"]} == {"undone", "rejected"}
    types = {r["key"]: r for r in m["by_change_type"]}
    assert set(types) == {"chart title / type", "answer only"} and types["chart title / type"]["proposals"] == 3
    assert m["phoenix_url"] is None


def test_a_change_applied_without_approve_is_reported_as_unauthorized(svc, store, sales, alice, gemini):
    gemini(propose())
    pid = svc.chat(alice, 4, "add a description", A)["proposal"]["id"]
    p = store.get_proposal(pid)
    p["status"] = "applied"  # applied behind the app's back: no "approved" in the audit log
    store.update_proposal(p)
    m = svc.metrics(store.get_user(alice), days=1)
    assert m["total"]["unauthorized"] == 1 and m["unauthorized"][0]["proposal_id"] == pid
