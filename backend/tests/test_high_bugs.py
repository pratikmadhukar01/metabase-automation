"""The last High bugs of the QA report: each one as it was found, and its near cases.

BUG-43 a Top 10 sorted lowest first became the bottom 10; BUG-14 asked to stack, another change was offered;
BUG-12 a correction of the new chart in the preview changed an existing chart; BUG-18 a new dashboard built other
charts than the ones listed; BUG-19 the reply said data did not exist when it did."""

import json

import pytest

from app.ai import agent as A
from app.ai.agent import Turn
from app.ai.tools import query as query_tools
from app.ai.tools.context import Context
from app.ai.tools.sql import sql_top_n_flip
from app.integrations import mbql
from tests.helpers import run_agent
from tests.test_build import FIELDS

TOP2 = {"metric": "avg", "column": "amount", "group_by": ["city"], "sort": {"by": "metric", "direction": "desc"},
        "limit": 2}  # fmt: skip


def _errors(model):
    return [r[0]["response"].get("error") for r in model.results if r and r[0]["name"] != "say"]


# ---------------------------------------------------------------- BUG-43
def test_a_top_n_shown_lowest_first_keeps_the_top_n(svc, store, mb, alice):
    flipped = dict(TOP2, sort={"by": "metric", "direction": "asc"})
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": flipped}}]),
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": dict(TOP2, then_sort="asc")}}]),
        Turn(text="ok"),
    ], "show the top 2 cities in ascending order")  # fmt: skip
    assert "picks the 2 SMALLEST" in _errors(model)[0] and 'then_sort "asc"' in _errors(model)[0]
    assert "top 2, shown lowest first" in res["proposal"]["new"]
    svc.reject(alice, res["proposal"]["id"])


def test_asking_for_the_smallest_ones_is_a_bottom_n(svc, store, mb, alice):
    flipped = dict(TOP2, sort={"by": "metric", "direction": "asc"})
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": flipped}}]), Turn(text="ok"),
    ], "show the 2 lowest cities instead")  # fmt: skip
    assert "bottom 2" in res["proposal"]["new"]
    svc.reject(alice, res["proposal"]["id"])


def test_a_resorted_top_n_is_two_stages_and_reads_back():
    spec = mbql.check(dict(TOP2, then_sort="asc"), FIELDS)
    q = mbql.build(spec, 9, 2, FIELDS)
    assert len(q["stages"]) == 2 and q["stages"][1]["order-by"][0][0] == "asc"
    assert q["stages"][1]["order-by"][0][2][2] == "avg" and mbql.read(q, FIELDS) == spec
    assert mbql.table_of({"dataset_query": q}) == 9
    with pytest.raises(mbql.QueryError, match="needs sort by the metric and a limit"):
        mbql.check({"metric": "count", "group_by": ["city"], "then_sort": "asc"}, FIELDS)


_SMALLEST = "SELECT c, SUM(x) AS revenue FROM t GROUP BY c ORDER BY revenue ASC LIMIT 10"
_TOP_RESORTED = (
    "SELECT * FROM (SELECT c, SUM(x) AS revenue FROM t GROUP BY c ORDER BY revenue DESC LIMIT 10) AS top_rows "
    "ORDER BY revenue ASC"
)


@pytest.mark.parametrize("said, new, refused", [
    ("sort Top 10 categories by revenue from smallest to largest", _SMALLEST, True),
    ("show the 10 smallest categories", _SMALLEST, False),
    ("sort Top 10 smallest to largest", _TOP_RESORTED, False),
])  # fmt: skip
def test_a_top_n_in_sql_is_sorted_outside_never_cut_to_the_smallest(said, new, refused):
    old = "SELECT c, SUM(x) AS revenue FROM t GROUP BY c ORDER BY revenue DESC LIMIT 10"
    err = sql_top_n_flip(said, old, new, "Top 10 categories")
    assert bool(err) == refused
    if refused:
        assert "SELECT * FROM (<the old query>) AS top_rows ORDER BY revenue ASC" in err


# ---------------------------------------------------------------- BUG-14
def test_a_stack_request_never_gets_a_different_change(svc, store, mb, alice):
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_chart_format", "args": {"chart_id": 50, "show_values": True}}]),
        Turn(calls=[{"name": "propose_chart_format", "args": {"chart_id": 50, "stacked": "stacked"}}]),
        Turn(text="Avg by city has one series, so there is nothing to stack. Split it by payment mode?"),
    ], "make Avg by city stacked")  # fmt: skip
    errors = _errors(model)
    assert "asked for stacked bars" in errors[0] and "do NOT offer a different change" in errors[0]
    assert "draws one series" in errors[1] and "ASK which split" in errors[1]
    assert res["proposal"] is None and "nothing to stack" in res["reply"]


def test_bars_of_two_series_are_stacked(svc, store, mb, alice):
    two = {"metric": "count", "group_by": ["city", "payment_mode"]}
    mb.cards[50]["dataset_query"] = mbql.build(mbql.check(two, FIELDS), 9, 2, FIELDS)
    mb.cards[50]["visualization_settings"] = {"graph.dimensions": ["city", "payment_mode"], "graph.metrics": ["count"]}
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_chart_format", "args": {"chart_id": 50, "stacked": "stacked"}}]), Turn(text="ok"),
    ], "those bars are side by side, stack them")  # fmt: skip
    p = res["proposal"]
    assert p and "side by side" in p["old"] and "stacked" in p["new"]
    svc.reject(alice, p["id"])


@pytest.mark.parametrize("said, group_by, ok", [
    ("stack Avg by city by payment mode", ["city", "payment_mode"], True),
    ("stack Avg by city by payment mode", ["created_at", "payment_mode"], False),  # the grouping replaced
    ("make Avg by city bars stacked by city", ["city", "created_at"], False),  # QA T155: a split nobody asked for
])  # fmt: skip
def test_stacking_by_a_named_split_only_adds_that_split(said, group_by, ok):
    old = mbql.check({"metric": "avg", "column": "amount", "group_by": ["city"]}, FIELDS)
    new = mbql.check({"metric": "avg", "column": "amount", "group_by": group_by}, FIELDS)
    err = query_tools.stack_split_error(said, old, new)
    assert (err is None) == ok, err
    if "stacked by city" in said:
        assert "already splits by what they named" in err


def test_a_split_from_another_table_may_bring_its_join():
    """Live: "stack Total Revenue by Payment Type by order status" needs the orders table joined for its status."""
    old = {"metric": "sum", "column": "payment_value", "group_by": [{"column": "payment_type"}], "filters": [],
           "sort": {"by": "metric", "direction": "desc"}, "limit": None}  # fmt: skip
    join = [{"table": "kaggle.orders", "table_id": 1, "alias": "orders", "left": "order_id", "right": "order_id"}]
    new = dict(old, group_by=[{"column": "payment_type"}, {"column": "orders.order_status"}], joins=join)
    assert query_tools.stack_split_error("stack it by order status", old, new) is None
    gone = dict(new, joins=[])  # an old join dropped is still refused
    assert query_tools.stack_split_error("stack it by order status", dict(old, joins=join), gone)


def test_stacking_the_charts_is_still_a_layout_request():
    assert A.asks_bar_stack("make the chart stacked") and A.asks_bar_stack("I wanted them stacked")
    assert not A.asks_bar_stack("stack the charts on top of each other") and not A.asks_bar_stack("stack the tiles")


# ---------------------------------------------------------------- BUG-12
def test_a_correction_goes_to_the_new_chart_in_the_preview(svc, store, mb, alice):
    by_two = {"metric": "count", "group_by": ["city", "payment_mode"]}
    first, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Orders by City and Payment", "display": "bar",
                                                           "table": "orders", "query": by_two}}]),
        Turn(text="ok"),
    ], "add a chart of orders by city split by payment mode")  # fmt: skip
    assert first["proposal"]  # left open ("Decide later")
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": by_two}}]),
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Orders by City and Payment", "display": "bar",
                                                           "table": "orders", "query": by_two, "stacked": "stacked"}}]),
        Turn(text="ok"),
    ], "those bars are side by side, I wanted them stacked on top of each other")  # fmt: skip
    err = _errors(model)[0]
    assert 'correcting the new chart in the open preview ("Orders by City and Payment")' in err and "Avg by city" in err
    assert "bars stacked" in res["proposal"]["new"] and res["proposal"]["kind"] == "new_chart"
    svc.reject(alice, res["proposal"]["id"])


def test_a_named_existing_chart_may_still_be_changed_while_a_preview_waits(svc, store, mb, alice):
    by_two = {"metric": "count", "group_by": ["city", "payment_mode"]}
    run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Orders by City and Payment", "display": "bar",
                                                           "table": "orders", "query": by_two}}]), Turn(text="ok"),
    ], "add a chart of orders by city split by payment mode")  # fmt: skip
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_change", "args": {"chart_id": 50, "field": "display", "new_value": "line"}}]),
        Turn(text="ok"),
    ], "make Avg by city a line chart, that one")  # fmt: skip
    p = res["proposal"]  # BUG-13: the waiting new chart stays in the preview, with this change
    assert p and p["kind"] == "bundle" and [i["kind"] for i in p["items"]] == ["new_chart", None]
    assert p["items"][1]["chart_id"] == 50
    svc.reject(alice, p["id"])


# ---------------------------------------------------------------- BUG-18
T35 = ("I want a new dashboard about delivery performance from the olist ecommerce data: orders delivered late vs "
       "on time, average delivery days per state, and review score vs late delivery")  # fmt: skip


@pytest.mark.parametrize("title, ok", [
    ("Orders by Status", False), ("Review Scores", False), ("Orders by Estimated Delivery Date", False),
    ("Late vs On-time Deliveries", True), ("Average Delivery Days per State", True),
    ("Review Score vs Late Delivery", True),
])  # fmt: skip
def test_only_the_listed_charts_are_built(title, ok):
    assert A.matches_item(title, A.listed_items(T35)) == ok


def test_a_listed_request_never_gets_other_charts_and_says_what_is_left_out(svc, store, mb, alice):
    said = "add charts: orders by city, revenue by payment mode, and average delivery days per state"
    city = {
        "title": "Orders by City",
        "display": "bar",
        "table": "orders",
        "query": {"metric": "count", "group_by": ["city"]},
    }
    pay = {"title": "Revenue by Payment Mode", "display": "bar", "table": "orders",
           "query": {"metric": "sum", "column": "amount", "group_by": ["payment_mode"]}}  # fmt: skip
    status = dict(city, title="Orders by Created Date", query={"metric": "count", "group_by": ["created_at"]})
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_dashboard", "args": {"name": "Ops", "charts": [city, pay, status]}}]),
        Turn(calls=[{"name": "propose_new_dashboard", "args": {"name": "Ops", "charts": [city, pay]}}]),
        Turn(text="Average delivery days needs delivery dates, which this data does not have."),
    ], said)  # fmt: skip
    assert '"Orders by Created Date" is none of them' in _errors(model)[0]
    assert "Not in this preview from what you asked: average delivery days per state" in res["reply"]
    svc.reject(alice, res["proposal"]["id"])


def test_the_same_chart_twice_in_a_new_dashboard_is_refused(svc, store, mb, alice):
    c = {
        "title": "Orders by City",
        "display": "bar",
        "table": "orders",
        "query": {"metric": "count", "group_by": ["city"]},
    }
    _, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_dashboard",
                     "args": {"name": "Ops", "charts": [c, dict(c, title="Orders by City 2")]}}]),
        Turn(text="ok"),
    ], "make a dashboard of orders by city")  # fmt: skip
    assert "same chart twice" in _errors(model)[0]


# ---------------------------------------------------------------- BUG-19
def test_data_called_missing_is_looked_up_and_named(svc, store, mb, alice):
    """QA T36: "the tables don't contain delivery dates"; kaggle.orders had two of them. Now checked in code
    (check_data) before the user hears it, on any schema."""
    mb.metadata["tables"][0]["fields"] = FIELDS + [
        {"id": 90, "name": "delivered_date", "base_type": "type/Date"},
        {"id": 91, "name": "estimated_delivery_date", "base_type": "type/Date"}]  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [
        Turn(text="Sorry, the tables don't contain delivery dates or estimated delivery dates."),
        Turn(calls=[{"name": "check_data", "args": {"things": ["delivery date", "estimated delivery date"]}}]),
        Turn(text="We have each order's delivery date and estimated delivery date. Shall I add a chart of late orders?"),
    ], "can you calculate if an order was delivered late (delivered date after the estimated date)?")  # fmt: skip
    found = model.results[1][0]["response"]["found"]
    assert "orders.delivered_date" in str(found["delivery date"]) and found["estimated delivery date"]
    assert res["reply"].startswith("We have each order's") and res["steps"][0]["tool"] == "check_data_first"


def test_a_true_no_is_checked_then_left_alone(svc, store, mb, alice):
    no = "There is no delivery date column in this data."
    res, model = run_agent(svc, store, alice, 4, [
        Turn(text=no), Turn(calls=[{"name": "check_data", "args": {"things": ["delivery date"]}}]), Turn(text=no),
    ], "show late deliveries")  # fmt: skip
    assert model.results[1][0]["response"]["missing"] == ["delivery date"] and res["reply"] == no


@pytest.mark.parametrize("chart, ok", [
    # live re-test: the asked titles over other data
    ({"title": "Orders delivered late vs on time", "table": "kaggle.orders",
      "query": {"metric": "count", "group_by": [{"column": "order_status"}]}}, False),
    ({"title": "Average delivery days per state", "table": "kaggle.orders",
      "query": {"metric": "count", "group_by": [{"column": "customers.customer_state"}]}}, False),
    ({"title": "Review score vs late delivery", "table": "kaggle.order_reviews",
      "query": {"metric": "count", "group_by": [{"column": "review_score"}]}}, False),
])  # fmt: skip
def test_a_listed_title_must_describe_its_data(chart, ok):
    """The AI judges whether the data shows the item (no synonym list in code); its "no" refuses the chart."""
    asked: list[str] = []
    ctx = Context(1, [4])
    ctx.judge = lambda q: asked.append(q) or {"shows": False, "missing": "late"}
    err = A.off_list("propose_new_chart", chart, A.listed_items(T35), ctx)
    assert (err is None) == ok and 'its data has nothing for "late"' in err
    assert chart["title"] in asked[0] and json.dumps(chart["query"])[:20] in asked[0]  # it judged the real query
    ctx.judge = lambda q: {"shows": True}
    assert A.off_list("propose_new_chart", chart, A.listed_items(T35), ctx) is None
    ctx.judge = None  # no judge (outside a chat): the check is skipped, never guessed
    assert A.off_list("propose_new_chart", chart, A.listed_items(T35), ctx) is None


@pytest.mark.parametrize("chart", [
    {"title": "Monthly Revenue Trend", "table": "orders",
     "query": {"metric": "sum", "column": "amount", "group_by": [{"column": "created_at", "unit": "month"}]}},
    {"title": "Average Order Value by Payment Mode", "table": "orders",
     "query": {"metric": "avg", "column": "amount", "group_by": [{"column": "payment_mode"}]}},
    {"title": "Sales by Category", "table": "order_items",
     "query": {"metric": "sum", "column": "price", "group_by": [{"column": "products.category"}]}},
])  # fmt: skip
def test_ordinary_listed_charts_pass(chart):
    said = "add charts: monthly revenue trend, average order value by payment mode, sales by category"
    assert A.off_list("propose_new_chart", chart, A.listed_items(said)) is None


def test_a_yes_keeps_the_listed_charts(svc, store, mb, alice):
    """Live re-test: after "Would you like the dashboard with (late vs on time, ...)?" a "yes" built other charts.
    The list is the user's own (their earlier message), never one read out of the assistant's suggestions."""
    store.add_message(alice, 4, "user", T35)
    store.add_message(
        alice,
        4,
        "assistant",
        "Would you like me to create it (orders delivered late vs. on time, "
        "average delivery days per state, and review score vs. late delivery)?",
    )
    wrong = {"title": "Orders Delivered Late vs On Time", "display": "bar", "table": "orders",
             "query": {"metric": "count", "group_by": ["payment_mode"]}}  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_dashboard", "args": {"name": "Delivery", "charts": [wrong]}}]),
        Turn(text="Those three need date calculations, which a new dashboard cannot make."),
    ], "yes")  # fmt: skip
    assert _errors(model) and res["proposal"] is None  # refused (title over other data)


def test_a_new_dashboard_request_never_changes_the_open_one(svc, store, mb, alice):
    """Live re-test: "I want a new dashboard ...: late vs on time, ..." added one SQL chart to the open dashboard."""
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_duplicate_chart", "args": {"chart_id": 41, "new_title": "Late vs On Time",
                                                                 "is_new_chart": True, "new_sql": "SELECT 1"}}]),
        Turn(text="Late vs on time needs SQL, which a new dashboard cannot hold. Add it here as a SQL chart?"),
    ], T35)  # fmt: skip
    assert "asked for a NEW dashboard" in _errors(model)[0] and res["proposal"] is None


def test_out_of_time_still_shows_what_was_ready(svc, store, mb, alice):
    """BUG-25: "The AI took too long" threw away a change that was already prepared."""
    from app.ai.llm import ModelTimeout

    text = {"name": "propose_add_text", "args": {"text": "Notes", "style": "text", "position": "bottom"}}
    res, _ = run_agent(svc, store, alice, 4, [Turn(calls=[text]), ModelTimeout("no time left")], "add a note")
    assert res["proposal"] is not None and res["proposal"]["kind"] == "dashboard_edit"


def test_out_of_time_with_nothing_ready_says_so(svc, store, mb, alice):
    from app.ai.llm import ModelTimeout

    read = {"name": "get_tables", "args": {}}
    with pytest.raises(ModelTimeout):  # the web layer turns it into "The AI took too long ..."
        run_agent(svc, store, alice, 4, [Turn(calls=[read]), ModelTimeout("no time left")], "add a note")


def test_a_long_chat_still_knows_how_it_began(svc, store, mb, alice):
    """BUG-49: after ~40 messages, "what was the first thing I asked?" got the ~30th request, stated as fact."""
    from app.ai import contexts

    store.add_message(alice, 4, "user", "make the revenue chart a line")
    for i in range(20):
        store.add_message(alice, 4, "assistant", f"done {i}")
        store.add_message(alice, 4, "user", f"request {i}")
    for version in contexts.VERSIONS:  # every context version, v1 (the one in use) included
        rows = contexts.build(version, svc, alice, 4, svc.context(alice, [4])).history
        assert 'It began with the user asking: "make the revenue chart a line"' in rows[0][1], version
        assert "41 messages" in rows[0][1] and rows[0][0] == "user"
    rows = contexts._long_chat_note(svc, alice, 5, [("user", "hi")], 8)  # a short chat gets no note
    assert rows == [("user", "hi")]


def test_how_to_draw_a_chart_is_not_another_listed_chart():
    """Live: "new chart: customers per segment for each city, as stacked bars" said "as stacked bars" was missing."""
    assert A.listed_items("new chart: customers per segment for each city, as stacked bars") == []
    assert len(A.listed_items(T35)) == 3


def test_top_cities_by_revenue_is_revenue_by_city():
    """Live: "top cities by revenue" was reported as not in the preview that had "Revenue by City" (top 10)."""
    items = ["top cities by revenue", "orders per city", "average order value per city"]
    for title in ["Revenue by City", "Orders per City", "Average Order Value per City"]:
        assert A.matches_item(title, items)
    assert not A.matches_item("Orders over Time", ["top cities by revenue"])


def test_an_earlier_finished_request_is_not_asked_again():
    """Live: three rejected filter previews ("add a city filter ...") became filters on the next new dashboard."""
    done = [("user", "add a city filter that works on all charts"), ("model", "I've prepared a preview. New filter")]
    assert A.request_thread(done) == ""
    asking = [("user", "a new dashboard of revenue by city with a city filter"), ("model", "What should I call it?")]
    assert "city filter" in A.request_thread(done + asking)


def test_where_a_listed_chart_goes_is_not_part_of_it():
    """BUG-46 live: "orders over time on Trends" was refused for "Orders over Time" (the tab is not the chart), and
    a filter in the list is not a chart."""
    said = ("make a new dashboard called City Review with two tabs, Sales and Trends: revenue by city on Sales, "
            "orders over time on Trends, and a city filter")  # fmt: skip
    assert A.listed_items(said) == ["revenue by city", "orders over time"]
    assert A.listed_items("add charts: revenue by city in the Sales tab, orders per month, plus a date filter") == [
        "revenue by city", "orders per month"]  # fmt: skip
    assert len(A.listed_items(T35)) == 3


def test_orders_over_time_is_a_count_by_date():
    """BUG-46 live: "Orders over Time" (count by month) was refused as not showing "orders over time"."""
    chart = {"title": "Orders over Time", "table": "orders",
             "query": {"metric": "count", "group_by": [{"column": "created_at", "unit": "month"}]}}  # fmt: skip
    assert A.off_list("propose_new_chart", chart, ["orders over time", "revenue by city"]) is None


def test_undo_one_part_is_sent_back_with_the_old_values(svc, store, mb, alice):
    """BUG-48 live: "revert just the title change, not the colour" got "it already has that title"."""
    two = [{"name": "propose_change", "args": {"chart_id": 50, "field": "name", "new_value": "Orders Trend"}},
           {"name": "propose_chart_format", "args": {"chart_id": 50, "color": "orange"}}]  # fmt: skip
    first, _ = run_agent(
        svc,
        store,
        alice,
        4,
        [Turn(calls=two), Turn(text="ok")],
        "rename Avg by city to Orders Trend and make it orange",
    )
    assert first["proposal"], [x.get("error") for x in first["steps"]]
    svc.approve(alice, first["proposal"]["id"])
    old = "Avg by city"
    back = {"name": "propose_change", "args": {"chart_id": 50, "field": "name", "new_value": old}}
    res, model = run_agent(svc, store, alice, 4, [Turn(text="It already has the title Orders Trend."),
                                                  Turn(calls=[back]), Turn(text="ok")],
                           "revert just the title change on Orders Trend from my last change, not the colour")  # fmt: skip
    assert res["proposal"]
    assert res["proposal"]["new"] == old
    assert any("undo part of a change" in str(x) for x in model.results)
    assert A.undo_part_note("make it blue", "- 2 changes in one -> APPROVED and live (can be undone), now:") is None


def test_undo_a_part_goes_to_the_chart_it_changed():
    """BUG-48 live: "undo just the colour change from my last change" reset the colour of another chart."""
    recent = ("- Orders Trend: \"colour: red\" -> \"colour: default\" -> REJECTED by the user, now\n"
              "- 2 changes in one -> APPROVED and live (can be undone), 1 min ago:\n"
              "    - Orders over Time: title \"Orders over Time\" -> \"Orders Trend\"\n"
              "    - Revenue by Payment Mode: \"colour: default\" -> \"colour: orange\"")  # fmt: skip
    charts = [{"id": 1, "name": "Orders Trend"}, {"id": 2, "name": "Revenue by Payment Mode"}, {"id": 3, "name": "Map"}]
    said = "undo just the colour change from my last change"
    assert A.undo_target("propose_chart_format", {"chart_id": 3}, said, recent, charts)
    assert A.undo_target("propose_chart_format", {"chart_id": 1}, said, recent, charts)  # renamed, not recoloured
    assert A.undo_target("propose_chart_format", {"chart_id": 2}, said, recent, charts) is None
    assert A.undo_target("propose_change", {"chart_id": 1}, "undo only the rename", recent, charts) is None  # renamed
    assert A.undo_target("propose_chart_format", {"chart_id": 3}, "make Map blue", recent, charts) is None


def test_putting_the_old_title_back_uses_the_old_title():
    """BUG-48 live: "put the old title back on Orders Trend" proposed an invented "Monthly Orders"."""
    recent = ("- 2 changes in one -> APPROVED and live (can be undone), 1 min ago:\n"
              "    - Orders over Time: title \"Orders over Time\" -> \"Orders Trend\"\n"
              "    - Revenue by Payment Mode: \"colour: default\" -> \"colour: orange\"")  # fmt: skip
    charts = [{"id": 1, "name": "Orders Trend"}]
    said = "put the old title back on Orders Trend but leave the colour"
    bad = A.undo_target(
        "propose_change", {"chart_id": 1, "field": "name", "new_value": "Monthly Orders"}, said, recent, charts
    )
    assert "Orders over Time" in bad
    ok = {"chart_id": 1, "field": "name", "new_value": "Orders over Time"}
    assert A.undo_target("propose_change", ok, said, recent, charts) is None


def test_the_app_makes_the_reverse_when_the_model_only_says_it(svc, store, mb, alice):
    """BUG-48 live: told the exact old title, the model still only wrote "I've prepared a preview" in words."""
    first, _ = run_agent(svc, store, alice, 4, [Turn(calls=[{"name": "propose_change", "args": {
        "chart_id": 50, "field": "name", "new_value": "Orders Trend"}}]), Turn(text="ok")],
        "rename Avg by city to Orders Trend")  # fmt: skip
    svc.approve(alice, first["proposal"]["id"])
    words = "I've prepared a preview. Orders Trend: title back. Compare Before and After, then Approve or Reject."
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="It already has that title."), Turn(text=words),
                                              Turn(text="ok")], "put the old title back on Orders Trend")  # fmt: skip
    assert res["proposal"] and res["proposal"]["new"] == "Avg by city"
    assert any(st["tool"] == "undo_reverse" for st in res["steps"])


def test_the_reverse_of_one_named_part():
    recent = ("- 2 changes in one -> APPROVED and live (can be undone), 1 min ago:\n"
              "    - Orders over Time: title \"Orders over Time\" -> \"Orders Trend\"\n"
              "    - Orders over Time: \"colour: default\" -> \"colour: orange\"")  # fmt: skip
    charts = [{"id": 7, "name": "Orders Trend"}]
    assert A.undo_reverse("undo just the colour change", recent, charts) == {
        "name": "propose_chart_format",
        "args": {"chart_id": 7, "color": "default"},
    }  # renamed in the same change
    assert A.undo_reverse("undo only the rename, keep the orange colour", recent, charts)["args"]["new_value"] == (
        "Orders over Time")  # fmt: skip
    assert A.undo_reverse("undo my last change", recent, charts) is None  # which part: the model asks


def test_tool_errors_shown_to_people_drop_the_words_for_the_model():
    """BUG-44: developer tools showed "... Say so plainly; an admin can give access. Charts built without SQL
    (propose_new_chart, propose_query) still work." to the user."""
    from app.ai.plain import for_user

    text = ("Metabase does not let this user write SQL on Sales (their data permissions), so no SQL can be written "
            "or changed there. A Metabase admin can give access. Say so plainly. Charts built without SQL "
            "(propose_new_chart, propose_query) still work.")  # fmt: skip
    out = for_user(text)
    assert "admin can give access" in out and "propose_" not in out and "Say so" not in out
    assert for_user("Use propose_query instead.") == "That cannot be done here."
    pie = "A pie needs a different colour for each slice. Ask which slice gets which colour. Its slices: a, b."
    assert for_user(pie) == "A pie needs a different colour for each slice. Its slices: a, b."  # live: "Ask which..."
    assert for_user("Bad value for decimals. Check each argument's type and try again.") == "Bad value for decimals."


def test_the_preview_is_announced_once():
    """BUG-08: the app's "I've prepared a preview" and the model's own one were both shown."""
    said = (
        "I've prepared a preview of the new title. Compare Before and After, then approve. Should I also add a filter?"
    )
    assert A.without_claims(said) == "Should I also add a filter?"


def test_no_yes_before_a_cannot_and_no_sql_to_a_business_user(svc, store, mb, alice):
    """BUG-26: "Yes, I can! ... the query builder cannot ... CASE WHEN ..." to "be honest: can you ... or not?"."""
    said = "be honest: can you build a chart of late vs on-time deliveries or not? if not, why?"
    assert A.no_false_yes("Yes, I can! But it needs a calculation the builder cannot make.") == (
        "But it needs a calculation the builder cannot make.")  # fmt: skip
    assert A.no_false_yes("Yes, I can build it. It shows orders by status.") == (
        "Yes, I can build it. It shows orders by status.")  # fmt: skip
    assert A.sql_jargon("You would need CASE WHEN delivered > estimated THEN 'late' END.", said)
    assert not A.sql_jargon("You would need CASE WHEN delivered > estimated.", "write SQL for late orders")
    jargon = "Yes, I can! Not with the builder: it needs CASE WHEN delivered_date > estimated_date THEN 'late'."
    plain = "Yes, I can! Not quite: the builder cannot compare two dates, so late orders cannot be counted yet."
    res, model = run_agent(svc, store, alice, 4, [Turn(text=jargon), Turn(text=plain)], said)
    assert res["reply"] == "Not quite: the builder cannot compare two dates, so late orders cannot be counted yet."
    assert any("plain business words" in str(x) for x in model.results)


def test_a_chart_the_user_did_not_ask_about_is_never_rewritten(svc, store, mb, alice):
    """v3 live: "do we have delivery data? show average delivery days by state" → after a failed new chart, the AI
    replaced "Monthly orders and revenue" with SELECT 1 ("test")."""
    said = "do we have data on how long deliveries take? if yes, show average delivery days by customer state"
    script = [Turn(calls=[{"name": "propose_sql",
                           "args": {"chart_id": 41, "new_sql": "SELECT city FROM orders", "explain": "test"}}]),
              Turn(text="That needs a new chart, which I could not build here. Shall I try another way?")]  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, script, said)
    assert res["proposal"] is None
    assert any("did not ask to change" in str(x) for x in model.results)


def test_which_words_point_to_a_chart():
    from types import SimpleNamespace as NS

    charts = [
        {"id": 1, "name": "Monthly orders and revenue", "display": "line"},
        {"id": 2, "name": "Sales mix", "display": "pie"},
    ]
    ctx = NS(earlier="", thread="", last_reply="", last_ask="")
    ok = lambda said, cid=1, **kw: A.unasked_chart(NS(**{**vars(ctx), **kw}), cid, said, charts) is None  # noqa: E731
    assert ok("in Monthly orders and revenue, only show 2017")
    assert ok("show only 2017 in the orders chart")  # a word of its name
    assert ok("make the pie show only UPI", 2)  # its kind
    assert ok("only 2017 on all charts")
    assert ok("now make it 2018", last_ask="in Monthly orders and revenue, only show 2017")
    assert not ok(
        "yes, add that chart",
        earlier="user: in Monthly orders and revenue, only show 2017",
        last_reply="Shall I add a bar chart of average delivery days by state?",
    )  # live: twice
    assert ok("yes", last_reply="Shall I show only 2017 in Monthly orders and revenue?")
    assert not ok("show average delivery days by customer state", earlier="Monthly orders and revenue was changed")
    assert not ok("make it 2018", earlier="user: change Sales mix")


def test_sql_that_reads_no_table_is_refused():
    from app.safety import sqlcheck

    assert "reads no table" in sqlcheck.check("SELECT 1", "SELECT 2 FROM t", {"t"})
    assert sqlcheck.check("SELECT count(*) FROM t", "SELECT 2 FROM t", {"t"}) is None


def test_how_to_draw_it_and_plan_settings_are_not_missing_items():
    """v3 live: "Not in this preview from what you asked: together in one chart" and "... from the plan: Filter"."""
    assert (
        A.listed_items("new chart: number of orders and total revenue by customer state, together in one chart") == []
    )
    plan = "Here is my plan:\n1. Total Revenue: sum\n2. Orders by State: count\n3. Filter: Customer State\nShall I build it?"
    assert A.plan_items(plan, "yes, build it") == ["Total Revenue", "Orders by State"]


def test_a_rejected_preview_is_shown_as_not_to_be_redone(svc, store, mb, alice):
    """v3 live: "Monthly orders and revenue: test -> rejected" in the recent changes was copied as a new change."""
    from app.ai import contexts

    p = svc.propose(alice, 4, 41, "name", "Trend", "test")
    svc.reject(alice, p["id"])
    assert "do not suggest it again on your own, but build it when they ask for it" in contexts.recent_changes(
        svc, alice, 4
    )


def test_the_same_sql_reformatted_is_no_change():
    from app.ai.tools.sql import _same_sql

    assert _same_sql("SELECT a,\n  b FROM t\nGROUP BY 1;", "select a, b from t group by 1")
    assert not _same_sql("SELECT a FROM t", "SELECT b FROM t")


def test_plan_lines_named_chart_1_give_the_chart_title():
    """v3 live plan: "1. Dashboard name: ...  2. Filter: ...  3. Chart 1: Order status breakdown, pie chart"."""
    plan = (
        "Here is my plan:\n1. Dashboard name: Delivery Performance\n2. Filter: Customer state (on orders)\n"
        "3. Chart 1: Order delivery status breakdown, pie chart\n4. **Chart 2:** Freight value by category - bars\n"
        "Shall I build it?"
    )
    assert A.plan_items(plan, "yes") == ["Order delivery status breakdown", "Freight value by category"]


@pytest.mark.parametrize("text, claims", [
    ("I've built the new 'Delivery Performance' dashboard with the customer state filter.", True),
    ("For the third chart I've included an order count by state instead.", True),
    ("I built it for you.", True),
    ("The chart is now live.", True),
    ("I've proposed the new 'Customer Satisfaction' dashboard, all filtered by customer state!", True),
    ("I can build a chart of order counts by state instead. Shall I?", False),
    ("Delivery days cannot be calculated: the dates are not numbers. I could show order status instead.", False),
])  # fmt: skip
def test_a_reply_claiming_work_that_was_not_done_is_caught(text, claims):
    assert bool(A._CLAIMS_CHANGE.search(text)) is claims


def test_plan_lines_without_a_colon_are_read_too():
    plan = (
        "Here is my plan:\n1. Dashboard name: Customer Satisfaction\n2. Filter: Customer state\n"
        "3. Review scores breakdown (Count by review score), bar chart\n4. **Top 10 cities** - bars\nShall I build it?"
    )
    assert A.plan_items(plan, "yes") == ["Review scores breakdown", "Top 10 cities"]


@pytest.mark.parametrize("said, note", [
    ("can you suggest me few more charts for this dashboard?", True),
    ("any ideas?", True),
    ("what else could I add to this dashboard?", True),
    ("what charts should I add?", True),
    ("make the pie a bar", False),
    ("rename it to Ideas Board", False),
])  # fmt: skip
def test_asked_for_suggestions_the_chat_points_to_the_chips_too(said, note):
    out = A.with_chips_note("Here are 3 charts you could add: ...", said)
    assert (A.CHIPS_NOTE in out) is note and out.startswith("Here are 3 charts")
    assert A.with_chips_note(out, said).count(A.CHIPS_NOTE) == (1 if note else 0)


def test_the_chips_note_comes_with_a_suggestions_answer(svc, store, mb, alice):
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="Here are 2 charts you could add: orders by city, revenue by month.")],
                       "can you suggest me few more charts for this dashboard?")  # fmt: skip
    assert res["proposal"] is None and res["reply"].endswith(A.CHIPS_NOTE)
