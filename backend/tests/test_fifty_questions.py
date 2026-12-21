"""The 50 real-user questions run live on dashboard 523 (2026-12-19): BUG-100 to BUG-111."""

import pytest

from app.ai import agent as A
from app.ai import plain
from app.ai.agent import Turn
from app.ai.tools import values
from app.ai.tools.context import Context
from app.changes import layout
from tests.helpers import run_agent

PREVIEW = "I've prepared a preview. {}. Compare Before and After, then Approve or Reject."
CITY = {"title": "Revenue by city", "display": "bar", "table": "orders",
        "query": {"metric": "sum", "column": "amount", "group_by": [{"column": "city"}]}}  # fmt: skip
GOOD = {"title": "Revenue by city", "display": "bar", "table": "orders", "explain": "Total sales per city.",
        "query": {"metric": "sum", "column": "amount", "group_by": [{"column": "city"}]}}  # fmt: skip
MODES = {"title": "Orders by payment mode", "display": "pie", "table": "orders",
         "query": {"metric": "count", "group_by": [{"column": "payment_mode"}]}}  # fmt: skip


def calls(*pairs):
    return Turn(calls=[{"name": n, "args": a} for n, a in pairs])


def _cities(monkeypatch):
    monkeypatch.setattr(values.m, "field_values", lambda fid: (["Mumbai", "Pune", "São Paulo Branch"], False))
    return [{"id": 7, "name": "city", "base_type": "type/Text", "display_name": "City"}]


def test_a_city_not_in_the_data_is_never_swapped_for_another(monkeypatch):
    """BUG-110: "copy the revenue chart but only for São Paulo" became Mumbai."""
    fields, ctx = _cities(monkeypatch), Context(1, [4])
    ctx.said = "copy the revenue chart but only for São Paulo"
    first = {"filters": [{"column": "city", "op": "=", "values": ["São Paulo"]}]}
    err = values.match_values(first, fields, ctx)
    assert err.startswith('"São Paulo" is not a city in this data') and "Use the one the user means" not in err
    swap = {"filters": [{"column": "city", "op": "=", "values": ["Mumbai"]}]}
    assert "Never use" in values.match_values(swap, fields, ctx)
    spelled = {"filters": [{"column": "city", "op": "=", "values": ["mumbai"]}]}
    assert values.match_values(spelled, fields, Context(1, [4])) is None and spelled["filters"][0]["values"] == [
        "Mumbai"
    ]


def test_a_result_it_cannot_see_is_never_named(svc, store, mb, alice):
    """BUG-100: "which city gives us the most money? just tell me" -> "São Paulo, by a significant margin"."""
    made_up = Turn(text="Based on the Revenue per City chart, São Paulo generates the most revenue by a wide margin.")
    honest = Turn(text="No chart on this dashboard shows revenue by city. Would you like me to add one?")
    res, model = run_agent(svc, store, alice, 4, [made_up, honest], "which city gives us the most money? just tell me")
    assert res["reply"].startswith("No chart on this dashboard") and "numbers_unseen" in str(res["steps"])
    res, _ = run_agent(svc, store, alice, 4, [made_up, made_up], "which city gives us the most money?")
    assert res["reply"] == A.NO_NUMBERS_REPLY
    assert not A.names_a_result("Do we have profit data?", "We don't have profit data in the tables.")


def test_same_as_last_time_is_the_last_change(svc, store, mb, alice):
    """BUG-106: "do the same thing you did last time" made a dashboard copy that was never made before."""
    p = svc.propose(alice, 4, 41, "display", "bar", "make it a bar")
    svc.reject(alice, p["id"])
    copy = calls(("propose_duplicate_dashboard", {"new_name": "Executive Summary"}))
    redo = calls(("propose_change", {"chart_id": 41, "field": "display", "new_value": "bar"}))
    res, model = run_agent(svc, store, alice, 4, [copy, redo], "do the same thing you did last time")
    assert "LAST change" in model.results[0][0]["response"]["error"]
    assert res["proposal"]["new"] == "bar" and res["proposal"]["field"] == "display"


def test_a_bare_yes_with_nothing_open_asks_what_to_do(svc, store, mb, alice):
    """BUG-107: "yes" after a rejected preview proposed it again."""
    p = svc.propose(alice, 4, 41, "display", "bar", "make it a bar")
    store.add_message(alice, 4, "user", "make it a bar")
    store.add_message(alice, 4, "assistant", PREVIEW.format("Revenue: chart type line -> bar"))
    svc.reject(alice, p["id"])
    res, model = run_agent(svc, store, alice, 4, [Turn(text="unused")], "yes")
    assert (
        res["reply"].startswith("That preview was rejected")
        and res["proposal"] is None
        and "answered_from_history" in str(res["steps"])
    )


def test_the_other_one_with_nothing_to_choose_is_asked(svc, store, mb, alice):
    """BUG-108: "no not that one, the other one" laid out every chart again."""
    res, model = run_agent(svc, store, alice, 4, [Turn(text="unused")], "no not that one, the other one")
    assert res["reply"].startswith("Which one do you mean?") and "answered_from_history" in str(res["steps"])
    assert not A.context_reply("rename one, line chart for the other", "", [], [], [])


def test_undo_with_nothing_approved_says_so(svc, store, mb, alice):
    """BUG-109: "undo what you just did" pointed to Undo when nothing was ever approved."""
    res, model = run_agent(svc, store, alice, 4, [Turn(text="unused")], "undo what you just did")
    assert res["reply"].startswith("Nothing has been approved yet") and "answered_from_history" in str(res["steps"])
    p = svc.propose(alice, 4, 41, "display", "bar", "make it a bar")
    svc.approve(alice, p["id"])
    assert A.context_reply("undo what you just did", "", store.history(alice, 4), [], []) is None


def test_a_chart_type_ask_never_becomes_another_change(svc, store, mb, alice):
    """BUG-105: "actually make it a bar chart again" (already a bar) got a new sort instead."""
    sort = calls(("propose_query", {"chart_id": 50, "query": {"metric": "avg", "column": "amount",
                                                              "group_by": [{"column": "city"}], "sort": "desc"}}))  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [sort, Turn(text="It is already a bar chart.")],
                           "actually make it a bar chart again")  # fmt: skip
    assert "only for a chart type" in model.results[0][0]["response"]["error"] and res["proposal"] is None
    assert not A.asks_type_only("make it a bar chart of revenue by month")


def test_direct_asks_in_casual_words_are_built():
    """BUG-102: "can u make a chart showing which ..." and "can I see orders by weekday" were offered."""
    for said in ("can u make a chart showing which payment method people use most", "can I see orders by weekday",
                 "i rejected that chart before but now i want it, add orders by hour"):  # fmt: skip
        assert A.asks_for_chart(said), said
    for said in ("Can you show me how many orders arrive late?", "what charts should I add for my CEO meeting",
                 "build me a new dashboard for the marketing team", "add a few charts about payments"):  # fmt: skip
        assert not A.asks_for_chart(said), said


def test_the_offer_list_stays_beside_the_preview(svc, store, mb, alice):
    """BUG-111: "suggest 3 charts, and add the best one directly" showed only the preview."""
    build = {"title": GOOD["title"], "display": "bar", "table": "orders", "query": GOOD["query"]}
    turn = calls(("offer_charts", {"charts": [GOOD, MODES]}), ("propose_new_chart", build))
    res, _ = run_agent(svc, store, alice, 4, [turn, Turn(text="ok")], "suggest 2 charts, and add the best one directly")
    assert res["proposal"]["kind"] == "new_chart"
    assert "**Orders by payment mode**" in res["reply"] and "**Revenue by city**" not in res["reply"]


def test_technical_failures_never_reach_the_user():
    """BUG-103: "Unknown column 'Customer ID' for the join with Customers" and "other schema kaggle" were shown."""
    for err in ("Unknown column 'Customer ID' for the join with Customers.",
                '"customers" is not the table this dashboard uses: its charts read "kaggle.customers".'):  # fmt: skip
        assert A.stopped_reason([{"tool": "propose_new_chart", "error": err}]) is None


def test_previews_count_the_tables_things():
    """BUG-104: "Number of records by Created At (month), where status is delivered"."""
    p = {"kind": "query", "old": "Count of rows by created_at (month)", "new": "Count of rows by created_at (month), "
         "where status is delivered", "counted": "orders"}  # fmt: skip
    out = plain.proposal_texts(p, {})
    assert out["new"].startswith("Number of orders by") and "records" not in out["old"]


def _tile(i, r, c):
    return {"id": i, "card_id": i, "row": r, "col": c, "size_x": 12, "size_y": 6, "dashboard_tab_id": None,
            "parameter_mappings": [], "series": [], "visualization_settings": {}}  # fmt: skip


@pytest.mark.parametrize("moved,anchor", [(5, 1), (5, 2), (2, 5), (1, 4), (3, 2), (4, 3)])
def test_beside_a_chart_with_no_room_keeps_every_size(moved, anchor):
    """BUG-101: the chart it went beside was cut to half width while the preview said it stays where it is (also
    when that chart is on the right edge)."""
    tiles = [_tile(i, (i - 1) // 2 * 6, (i - 1) % 2 * 12) for i in range(1, 7)]
    was = {d["id"]: (d["row"], d["col"]) for d in tiles}
    out = {d["id"]: d for d in layout.apply_layout(tiles, moved, "place_beside", anchor=anchor)}
    t, a = out[moved], out[anchor]
    assert all(d["size_x"] == 12 and d["size_y"] == 6 for d in out.values())
    assert (a["row"], a["col"]) == was[anchor] and t["row"] == a["row"] and abs(t["col"] - a["col"]) == 12
    spots = {(d["row"], d["col"]) for d in out.values()}
    assert len(spots) == 6 and spots == set(was.values())  # no overlap, no hole


def test_a_chart_type_ask_never_makes_a_new_chart(svc, store, mb, alice):
    """BUG-105 (re-test): "actually make it a bar chart again" on a bar chart made a new bar chart instead."""
    new = calls(("propose_new_chart", CITY))
    res, model = run_agent(svc, store, alice, 4, [new, Turn(text="It is already a bar chart.")],
                           "actually make it a bar chart again")  # fmt: skip
    assert "only for a chart type" in model.results[0][0]["response"]["error"] and res["proposal"] is None


def test_a_one_chart_plan_for_a_direct_ask_is_sent_back(svc, store, mb, alice):
    """BUG-102 (re-test): "can I see orders by weekday" got "Here is my plan: ... Shall I build it?"."""
    plan = Turn(text="Here is my plan:\nOrders by Weekday: number of orders by weekday, bar chart\nShall I build it?")
    build = calls(("propose_new_chart", CITY))
    res, _ = run_agent(svc, store, alice, 4, [plan, build, Turn(text="ok")], "can I see revenue by city")
    assert res["proposal"]["kind"] == "new_chart" and "build_asked" in str(res["steps"])
    assert not A.offers_instead("Which date should it use: order date or delivery date?")


def test_undo_after_a_rejected_preview_says_nothing_changed(svc, store, mb, alice):
    """BUG-109 (re-test): earlier approved changes, then a rejected preview: "undo what you just did"."""
    p = svc.propose(alice, 4, 41, "display", "bar", "make it a bar")
    svc.approve(alice, p["id"])
    q = svc.propose(alice, 4, 41, "name", "Sales", "rename it")
    svc.reject(alice, q["id"])
    reply = A.context_reply("undo what you just did", "", store.history(alice, 4), [], [])
    assert reply and reply.startswith("Your last preview was not approved")


def test_a_build_method_sentence_goes_whole():
    """A sentence about how a chart is built goes whole, even with a chart title in quotes (it left "The")."""
    said = plain.say('Sure. The "Revenue by City" chart is built using our query builder. It adds up sales.', {})
    assert said == "Sure. It adds up sales."
