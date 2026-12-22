"""FEAT-8 stage B, step 1: what a message asks for is the AI's reading of it (app/ai/intent.py), not keyword rules.
With no reading (no AI, a slow answer), the older check decides."""

import time

from app.ai import agent as A
from app.ai import intent
from app.ai.agent import Turn
from app.ai.tools import build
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


# ---------------------------------------------------------------- step 2: undo, yes, the other one, dashboards, moves
PREVIEW = "I've prepared a preview. {}. Compare Before and After, then Approve or Reject."


def reading(said: str, **yes) -> Context:
    ctx = Context(1, [4])
    ctx.said = said
    ctx.intent = intent.Intent(answer=dict(NO_CHANGE, **yes))
    return ctx


def test_undo_in_any_words_is_answered_from_what_happened(svc, store, mb, alice):
    """ "take that back pls" has no word the old rule knew. The first call ran beside the reading and is dropped."""
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="unused")], "take that back pls", intent=said(undo=True))
    assert res["reply"].startswith("Nothing has been approved yet") and "answered_from_history" in str(res["steps"])
    assert not A.context_reply("take that back pls", "", [], [], [])  # the old rule did not see it


def test_a_yes_in_any_words_after_a_rejected_preview(svc, store, mb, alice):
    p = svc.propose(alice, 4, 41, "display", "bar", "make it a bar")
    store.add_message(alice, 4, "user", "make it a bar")
    store.add_message(alice, 4, "assistant", PREVIEW.format("Revenue: chart type line -> bar"))
    svc.reject(alice, p["id"])
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="unused")], "go on then", intent=said(agrees=True))
    assert res["reply"].startswith("That preview was rejected") and res["proposal"] is None


def test_ok_thanks_after_an_answer_asks_for_nothing(svc, store, mb, alice):
    """A yes that asks for no change ("ok thanks") is never met with "which chart would you like me to add?"."""
    store.add_message(alice, 4, "user", "how much did Pune make?")
    store.add_message(alice, 4, "assistant", "Pune made ₹9.5L.")
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="You're welcome!")], "ok thanks", intent=said(agrees=True))
    assert res["reply"] == "You're welcome!"
    store.add_message(alice, 4, "assistant", "Pune made ₹9.5L.")
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="unused")], "sure, stick it on",
                       intent=said(agrees=True, change=True))  # fmt: skip
    assert res["reply"].startswith("Which chart would you like me to add?")


def test_the_other_one_in_any_words(svc, store, mb, alice):
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="unused")], "wrong one mate", intent=said(other_one=True))
    assert res["reply"].startswith("Which one do you mean?")


def test_a_new_dashboard_in_any_words_is_never_built_on_this_one(svc, store, mb, alice):
    new = calls(("propose_new_chart", {"title": "Revenue", "display": "scalar", "table": "orders",
                                       "query": {"metric": "sum", "column": "amount"}}))  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [new, Turn(text="Which charts should it have?")],
                           "spin up a fresh board for payments", intent=said(new_dashboard=True, change=True))  # fmt: skip
    assert "NEW dashboard" in model.results[0][0]["response"]["error"] and not mb.created


def test_an_empty_dashboard_in_any_words(mb):
    ctx = reading("a fresh board, nothing on it yet", new_dashboard=True, empty_dashboard=True)
    chart = {"title": "Total Orders", "display": "scalar", "table": "orders", "query": {"metric": "count"}}
    assert "EMPTY dashboard" in build.propose_new_dashboard(ctx, 4, "Fresh", [chart])["error"]
    assert build.propose_new_dashboard(ctx, 4, "Fresh", [])["status"] == "proposal_saved"


def test_moves_are_the_readings_not_the_words(mb):
    """ "a Payments tab with the payment stuff in it" moves charts though no move word is there; "the revenue one
    goes to Payments" moves one chart."""
    ctx = reading("a Payments tab, nothing in it", change=True)
    assert "only for a new tab" in build.propose_add_tab(ctx, 4, "Payments", [41, 42])["error"]
    ctx = reading("a Payments tab with the payment stuff in it", change=True, moves_charts=True)
    assert build.propose_add_tab(ctx, 4, "Payments", [41, 42])["status"] == "proposal_saved"
    ctx = reading("revenue one goes to a new Payments tab", change=True, moves_charts=True, one_chart_moved=True)
    assert "ONE chart" in build.propose_add_tab(ctx, 4, "Payments", [41, 42])["error"]


def test_ok_thanks_after_an_offer_builds_nothing(svc, store, mb, alice):
    """Live: "ok thanks" after "Would you like me to add it?" built the offered chart: "ok" was a yes by keyword."""
    look = Turn(calls=[{"name": "ask_data", "args": {"table": "orders", "title": "Revenue in Pune", "query": PUNE}}])
    res, _ = run_agent(svc, store, alice, 4, [look, Turn(text="Pune brought in ₹9.5L.")], "how much did Pune make?")
    store.add_message(alice, 4, "assistant", res["reply"])
    assert svc.offered_specs(alice, 4)
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="You're welcome!")], "ok thanks", intent=said())
    assert res["proposal"] is None and res["reply"] == "You're welcome!"
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="unused")], "ok go on", intent=said(agrees=True, change=True))
    assert res["proposal"] and res["proposal"]["kind"] == "new_chart"


def test_the_wrong_one_is_never_taken_for_undo(svc, store, mb, alice):
    """Live: "wrong one mate" was read as undo too and got "nothing to undo"; picking the wrong one is asked about."""
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="unused")], "wrong one mate",
                       intent=said(undo=True, other_one=True))  # fmt: skip
    assert res["reply"].startswith("Which one do you mean?")


# ---------------------------------------------------------------- step 3: offer picks and layout places
def test_the_offered_charts_taken_are_the_ais_reading():
    """ "the payment one and the last" has no number the old rule could pick; the AI's numbers are kept only when
    they are on the list."""
    offered = ["Revenue by Weekday", "Average Order Value by Payment Mode", "Orders by Hour"]
    ctx = reading("the payment one and the last", agrees=True, change=True)
    ctx.judge = lambda q: {"picked": [2, 3, 9, "x"]}
    assert A.picked_by_ai(ctx, offered, ctx.said) == offered[1:]
    ctx.judge = lambda q: {"picked": [7]}
    assert A.picked_by_ai(ctx, offered, ctx.said) is None  # nothing real: the older pick decides
    ctx.judge = None
    assert A.picked_by_ai(ctx, offered, ctx.said) is None


def test_where_a_chart_goes_is_the_ais_reading(mb):
    from app.ai.tools.layout import placement_asked
    from app.integrations import metabase as m

    dash = m.get_dashboard(4)
    ctx = reading("stick revenue right by the orders one")
    asked = []
    ctx.judge = lambda q: (asked.append(q), {"place": "beside", "chart": 41})[1]
    assert placement_asked(dash, ctx.said, 40, ctx) == ("place_beside", 41)
    assert placement_asked(dash, ctx.said, 40, ctx) == ("place_beside", 41) and len(asked) == 1  # read once
    ctx = reading("drop it down to the third line")
    ctx.judge = lambda q: {"place": "row", "row": 3}
    assert placement_asked(dash, ctx.said, 40, ctx) == ("move_to_row", 3)
    ctx = reading("stick revenue next to chart 999")
    ctx.judge = lambda q: {"place": "beside", "chart": 999}  # not on the dashboard
    assert placement_asked(dash, ctx.said, 40, ctx) is None
    ctx = reading("put Revenue on row 3")
    ctx.judge = lambda q: None  # no reading: the words decide
    assert placement_asked(dash, ctx.said, 40, ctx) == ("move_to_row", 3)


def test_a_gap_in_one_row_is_never_a_whole_rearrange_whatever_the_words(mb):
    ctx = reading("there's a hole after the pie, sort it", change=True, close_gap=True)
    assert "close a gap" in build_arrange(ctx)["error"]
    ctx = reading("tidy the whole board, 2 a row", change=True, close_gap=True, arrange_all=True)
    assert "error" not in build_arrange(ctx)


def build_arrange(ctx):
    from app.ai.tools.layout import propose_arrange

    return propose_arrange(ctx, 4, per_row=2)


def test_picks_read_as_no_yes_still_go_to_the_ai_pick():
    """Live: "the second and the last one" was read as no plain yes (agrees false, build true); the picks were lost
    and the AI rebuilt them in extra rounds. Any reply that may take offered charts is asked which; "ok thanks" none."""
    assert A.may_take_offer(reading("the second and the last one", build=True, change=True))
    assert not A.may_take_offer(reading("ok thanks"))
    ctx = reading("ok thanks", agrees=True)
    ctx.judge = lambda q: {"picked": []}
    assert A.picked_by_ai(ctx, ["A", "B"], ctx.said) == []  # none taken


def test_a_gap_in_a_row_needs_no_chart_and_is_never_asked_which_chart(svc, store, mb, alice):
    """Live: "there's a hole in the second row, sort it" was sent with no chart, then with one, and the "which chart?"
    guard asked the user to pick a chart for a row."""
    from app.ai.tools.layout import propose_layout

    ctx = reading("there's a hole in the second row, sort it", change=True, close_gap=True)
    ctx.said = ""  # the row decides, not words
    assert "needs chart_id" not in str(propose_layout(ctx, action="close_gap", row=2))  # the row is enough
    assert "needs chart_id" in propose_layout(ctx, action="move_to_top")["error"]
    gap = calls(("propose_layout", {"chart_id": 41, "action": "close_gap", "row": 2}))
    res, model = run_agent(svc, store, alice, 4, [gap, Turn(text="There is no gap in that row.")],
                           "there's a hole in the second row, sort it", intent=said(change=True, close_gap=True))  # fmt: skip
    assert "did not say which chart" not in str(model.results)
