"""Live (dashboard 717): "add two new tabs for finance and sales" moved every chart twice and stacked them at the
left; "sales first, then finance" renamed the tabs instead of reordering them; "why did you change ...?" got
another change, and its rename check took half the sentence for a name."""

from app.ai import agent as A
from app.ai.agent import Turn
from app.ai.tools.build import rename_targets
from app.changes.dashboard import apply_edit
from tests import fakes
from tests.helpers import run_agent

COMPLAINT = ("why did you change the charts arrangement ?and i asked for arrangement not rename so due to that we "
             "have all charts now on finance team tab")  # fmt: skip


def calls(*pairs):
    return Turn(calls=[{"name": n, "args": a} for n, a in pairs])


def _dash():
    cards = [fakes.dashcard(1, 11, 0, 0), fakes.dashcard(2, 12, 0, 12), fakes.dashcard(3, 13, 4, 0),
             fakes.dashcard(4, 14, 4, 12), fakes.dashcard(5, 15, 8, 0, size_x=24)]  # fmt: skip
    for c in cards:
        c["card"] = {"id": c["card_id"], "name": f"C{c['card_id']}"}
    return {"parameters": [], "tabs": [], "dashcards": cards}


def _find(dash):
    return lambda cid: next((dc for dc in dash["dashcards"] if dc["card_id"] == cid), None)


def test_charts_moved_to_a_new_tab_keep_their_places_and_both_tabs_close_up():
    dash = _dash()
    out = apply_edit(dash, {"type": "add_tab", "name": "Sales", "move_chart_ids": [11, 14], "first_tab": "Finance"},
                     _find(dash))  # fmt: skip
    new = {t["name"]: t["id"] for t in out["tabs"]}["Sales"]
    at = {dc["id"]: (dc["dashboard_tab_id"] == new, dc["row"], dc["col"], dc["size_x"]) for dc in out["dashcards"]}
    assert at[1] == (True, 0, 0, 12) and at[4] == (True, 0, 12, 12)  # side by side, as wide as before
    assert at[2] == (False, 0, 12, 12) and at[3] == (False, 0, 0, 12) and at[5] == (False, 4, 0, 24)  # no gaps left


def test_tabs_are_reordered_not_renamed():
    dash = _dash()
    dash["tabs"] = [{"id": 1, "name": "Finance", "position": 0}, {"id": 2, "name": "Sales", "position": 1}]
    out = apply_edit(dash, {"type": "reorder_tabs", "order": ["Sales", "Finance"]}, _find(dash))
    assert [(t["name"], t["id"], t["position"]) for t in out["tabs"]] == [("Sales", 2, 0), ("Finance", 1, 1)]


def _two_tabs(mb):
    mb.dashboards[4]["tabs"] = [{"id": 7, "name": "Finance", "position": 0}, {"id": 8, "name": "Sales", "position": 1}]
    for dc in mb.dashboards[4]["dashcards"]:
        dc["dashboard_tab_id"] = 7


def test_sales_first_is_a_new_order_and_a_rename_for_it_is_sent_back(svc, store, mb, alice):
    _two_tabs(mb)
    swap = calls(("propose_rename", {"renames": [{"what": "tab", "name": "Finance", "new_name": "Sales Team"},
                                                 {"what": "tab", "name": "Sales", "new_name": "Finance Team"}]}))  # fmt: skip
    order = calls(("propose_reorder_tabs", {"order": ["Sales", "Finance"]}))
    res, model = run_agent(svc, store, alice, 4, [swap, order], "can we change the arrangement of tabs? i want sales "
                                                                "first then finance")  # fmt: skip
    assert "ORDER" in model.results[0][0]["response"]["error"]
    p = res["proposal"]
    assert p["edit"]["type"] == "reorder_tabs" and p["new"].startswith("Tabs: Sales (0 charts), Finance (")
    svc.approve(alice, p["id"])
    tabs = sorted(mb.dashboards[4]["tabs"], key=lambda t: t["position"])
    assert [(t["name"], t["id"]) for t in tabs] == [("Sales", 8), ("Finance", 7)]


def test_a_chart_goes_to_one_tab_per_request(svc, store, mb, alice):
    both = calls(("propose_add_tab", {"name": "Finance", "chart_ids": [41, 42], "first_tab_name": "Overview"}),
                 ("propose_add_tab", {"name": "Sales", "chart_ids": [41, 42, 50], "first_tab_name": "Overview"}))  # fmt: skip
    split = calls(("propose_add_tab", {"name": "Sales", "chart_ids": [50], "first_tab_name": "Overview"}))
    res, model = run_agent(svc, store, alice, 4, [both, split, Turn(text="ok")],
                           "add two new tabs called Finance and Sales for the finance and sales team")  # fmt: skip
    assert "only one tab" in model.results[0][1]["response"]["error"]
    assert res["proposal"]["new"] == "Tabs: Finance (the other charts), Sales (with Avg by city moved there)"


def test_why_did_you_is_answered_and_never_another_change(svc, store, mb, alice):
    _two_tabs(mb)
    move = calls(("propose_move_to_tab", {"tab": "Sales", "chart_ids": [41]}))
    answer = Turn(text="I renamed the tabs to change their order, so the charts stayed with the old tab. Undo in "
                       "History puts everything back.")  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [move, answer], COMPLAINT)
    assert "asking WHY" in model.results[0][0]["response"]["error"] and res["proposal"] is None
    assert "Undo in History" in res["reply"]
    assert A.asks_why("why are all my charts moved to finance?") and A.asks_why("Why didn't you add the chart?")
    for asked in ("why is the last chart not the same size as the others?", "why not add a city filter?",
                  "why did you move it? please put it back"):  # fmt: skip
        assert not A.asks_why(asked)


def test_a_question_keeps_its_answer_without_the_untrue_part():
    said = ("I've now proposed adding the Orders by Hour chart. You can approve it in the preview above! Earlier you "
            "rejected that chart a few times, so I held back.")  # fmt: skip
    assert A.honest_reply(said, [], "Why didn't you add the hour of day chart earlier?") == (
        "Earlier you rejected that chart a few times, so I held back."
    )
    assert "nothing was prepared" in A.honest_reply(said, [], "add the hour of day chart")


def test_a_name_is_never_the_rest_of_a_sentence():
    assert rename_targets(COMPLAINT) == []
    assert rename_targets("rename Tab 1 to Sales and Tab 2 to Costs") == ["Sales", "Costs"]


def test_a_chart_asked_for_is_built_not_offered(svc, store, mb, alice):
    """BUG-93 (live): "Show average freight value by product category" was offered 4 times, then "nothing prepared"."""
    offer = calls(("offer_charts", {"charts": [{"title": "Avg by payment mode", "display": "bar", "table": "orders",
                                                "query": {"metric": "avg", "column": "amount",
                                                          "group_by": [{"column": "payment_mode"}]}}]}))  # fmt: skip
    query = {"metric": "avg", "column": "amount", "group_by": [{"column": "payment_mode"}]}
    build = calls(("propose_new_chart", {"title": "Average Amount by Payment Mode", "display": "bar", "table": "orders",
                                         "query": query}))  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [offer, build], "Show average amount by payment mode")
    assert "build it now" in model.results[0][0]["response"]["error"] and res["proposal"]["kind"] == "new_chart"
    assert not A.asks_for_chart("show me some chart ideas") and not A.asks_for_chart("suggest some charts")
    assert not A.asks_for_chart("Can you show me how many orders arrive late?")
