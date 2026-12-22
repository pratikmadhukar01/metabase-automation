"""FEAT-8 stage B, step 1: what a message asks for is the AI's reading of it (app/ai/intent.py), not keyword rules.
With no reading (no AI, a slow answer), the older check decides."""

import time

from app.ai import agent as A
from app.ai import intent
from app.ai.agent import Turn
from app.ai.tools.context import Context
from tests.helpers import run_agent
from tests.test_bundle import calls

PUNE = {"metric": "sum", "column": "amount", "filters": [{"column": "city", "op": "=", "values": ["Pune"]}]}
WEEKDAY = {"metric": "sum", "column": "amount", "group_by": [{"column": "created_at", "unit": "day-of-week"}]}
NO_CHANGE = {"build": False, "ideas": False, "change": False, "data_question": False, "why": False, "redo": False,
             "type_only": False}  # fmt: skip


def said(**yes):
    return dict(NO_CHANGE, **yes)


def test_the_question_carries_the_message_the_last_reply_and_every_answer_asked():
    q = intent.question("add charts: revenue by weekday", "Here is the revenue.")
    assert "add charts: revenue by weekday" in q and "Here is the revenue." in q
    assert all(f'"{k}": true|false' in q for k in intent.QUESTIONS)


def test_a_reading_is_used_and_anything_else_falls_back():
    ctx = Context(1, [4])
    ctx.intent = intent.Intent(answer={"build": True, "why": "maybe"})
    assert intent.wants(ctx, "build", lambda: False) is True
    assert intent.wants(ctx, "why", lambda: True) is True  # not a yes/no: the older check decides
    assert intent.wants(ctx, "redo", lambda: False) is False
    assert intent.wants(Context(1, [4]), "build", lambda: True) is True  # no reading at all


def test_the_reading_runs_in_the_background_and_a_slow_one_is_not_waited_for(monkeypatch):
    monkeypatch.setattr(intent, "WAIT_SECONDS", 0.05)
    asked = []
    slow = intent.read(lambda q: (asked.append(q), time.sleep(0.5), {"build": True})[2], "add it", "")
    assert slow.wants("build") is None  # the guard's own check decides
    quick = intent.read(lambda q: {"build": True}, "add it", "")
    assert quick.wants("build") is True and asked
    broken = intent.read(lambda q: 1 / 0, "add it", "")
    assert broken.wants("build") is None
    assert intent.read(None, "add it", "").wants("build") is None


def test_several_charts_asked_at_once_are_built_not_offered(svc, store, mb, alice):
    """Live (stage A runs): "add charts: revenue by weekday and average order value by payment mode" was offered.
    The keyword rule saw "charts" and took it for a plan; the AI's reading sees two charts asked for."""
    offer = calls(("offer_charts", {"charts": [{"title": "Revenue by Weekday", "display": "bar", "table": "orders",
                                                "query": WEEKDAY}]}))  # fmt: skip
    build = calls(("propose_new_chart", {"title": "Revenue by Weekday", "display": "bar", "table": "orders",
                                         "query": WEEKDAY}))  # fmt: skip
    ask = "add charts: revenue by weekday and average order value by payment mode"
    assert not A.asks_for_chart(ask)  # what the old rule said
    res, model = run_agent(svc, store, alice, 4, [offer, build], ask, intent=said(build=True, change=True))
    assert "build it now" in model.results[0][0]["response"]["error"] and res["proposal"]["kind"] == "new_chart"


def test_a_data_question_in_any_words_changes_nothing(svc, store, mb, alice):
    """ "pune numbers pls" has none of the question words the old rule knew; the AI reads it as a data question."""
    args = {"dashboard_id": 4, "title": "Revenue in Pune", "display": "scalar", "table": "orders", "query": PUNE}
    build = Turn(calls=[{"name": "propose_new_chart", "args": args}])
    look = Turn(calls=[{"name": "ask_data", "args": {"table": "orders", "title": "Revenue in Pune", "query": PUNE}}])
    assert not A.asks_data_only("pune numbers pls")
    res, _ = run_agent(svc, store, alice, 4, [build, look, Turn(text="Pune brought in ₹9.5L.")], "pune numbers pls",
                       intent=said(data_question=True))  # fmt: skip
    assert res["proposal"] is None and not mb.created
    assert "question about the data" in str(res["steps"][0].get("error"))


def test_a_reading_of_a_change_lets_a_chart_be_built_whatever_the_words(svc, store, mb, alice):
    """The old rule took "how much did Pune make? add a chart for it" apart by words; the reading decides."""
    args = {"dashboard_id": 4, "title": "Revenue in Pune", "display": "scalar", "table": "orders", "query": PUNE}
    build = Turn(calls=[{"name": "propose_new_chart", "args": args}])
    res, _ = run_agent(svc, store, alice, 4, [build], "how much did Pune make? stick that on the board",
                       intent=said(data_question=True, change=True, build=True))  # fmt: skip
    assert res["proposal"] and res["proposal"]["kind"] == "new_chart"


def test_a_complaint_in_any_words_gets_an_answer_not_a_change(svc, store, mb, alice):
    """ "who told you to touch my pie??" is a complaint about what was done: answered, never another change."""
    change = calls(("propose_change", {"chart_id": 44, "field": "display", "value": "bar"}))
    res, model = run_agent(svc, store, alice, 4, [change, Turn(text="I changed its colour; Undo in History.")],
                           "who told you to touch my pie??", intent=said(why=True))  # fmt: skip
    assert "asking WHY" in model.results[0][0]["response"]["error"] and res["proposal"] is None
