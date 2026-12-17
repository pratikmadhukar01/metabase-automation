"""The last High bugs of the QA report: each one as it was found, and its near cases.

BUG-43 a Top 10 sorted lowest first became the bottom 10; BUG-14 asked to stack, another change was offered;
BUG-12 a correction of the new chart in the preview changed an existing chart; BUG-18 a new dashboard built other
charts than the ones listed; BUG-19 the reply said data did not exist when it did."""

import pytest

from app.ai import agent as A
from app.ai.agent import Turn
from app.ai.tools import query as query_tools
from app.ai.tools.sql import sql_top_n_flip
from app.integrations import mbql
from tests.helpers import run_agent
from tests.test_build import FIELDS, mb  # noqa: F401  (the fake Sales dashboard 4: charts 41, 42 SQL, 50 "Avg by city")

TOP2 = {"metric": "avg", "column": "amount", "group_by": ["city"], "sort": {"by": "metric", "direction": "desc"},
        "limit": 2}  # fmt: skip


def _errors(model):
    return [r[0]["response"].get("error") for r in model.results if r and r[0]["name"] != "say"]


# ---------------------------------------------------------------- BUG-43
def test_a_top_n_shown_lowest_first_keeps_the_top_n(svc, store, mb, alice):  # noqa: F811
    flipped = dict(TOP2, sort={"by": "metric", "direction": "asc"})
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": flipped}}]),
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": dict(TOP2, then_sort="asc")}}]),
        Turn(text="ok"),
    ], "show the top 2 cities in ascending order")  # fmt: skip
    assert "picks the 2 SMALLEST" in _errors(model)[0] and 'then_sort "asc"' in _errors(model)[0]
    assert "top 2, shown lowest first" in res["proposal"]["new"]
    svc.reject(alice, res["proposal"]["id"])


def test_asking_for_the_smallest_ones_is_a_bottom_n(svc, store, mb, alice):  # noqa: F811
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


@pytest.mark.parametrize("said, new, refused", [
    ("sort Top 10 categories by revenue from smallest to largest", "SELECT c, SUM(x) AS revenue FROM t GROUP BY c ORDER BY revenue ASC LIMIT 10", True),
    ("show the 10 smallest categories", "SELECT c, SUM(x) AS revenue FROM t GROUP BY c ORDER BY revenue ASC LIMIT 10", False),
    ("sort Top 10 smallest to largest", "SELECT * FROM (SELECT c, SUM(x) AS revenue FROM t GROUP BY c ORDER BY revenue DESC LIMIT 10) AS top_rows ORDER BY revenue ASC", False),
])  # fmt: skip
def test_a_top_n_in_sql_is_sorted_outside_never_cut_to_the_smallest(said, new, refused):
    old = "SELECT c, SUM(x) AS revenue FROM t GROUP BY c ORDER BY revenue DESC LIMIT 10"
    err = sql_top_n_flip(said, old, new, "Top 10 categories")
    assert bool(err) == refused
    if refused:
        assert "SELECT * FROM (<the old query>) AS top_rows ORDER BY revenue ASC" in err


# ---------------------------------------------------------------- BUG-14
def test_a_stack_request_never_gets_a_different_change(svc, store, mb, alice):  # noqa: F811
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_chart_format", "args": {"chart_id": 50, "show_values": True}}]),
        Turn(calls=[{"name": "propose_chart_format", "args": {"chart_id": 50, "stacked": "stacked"}}]),
        Turn(text="Avg by city has one series, so there is nothing to stack. Split it by payment mode?"),
    ], "make Avg by city stacked")  # fmt: skip
    errors = _errors(model)
    assert "asked for stacked bars" in errors[0] and "do NOT offer a different change" in errors[0]
    assert "draws one series" in errors[1] and "ASK which split" in errors[1]
    assert res["proposal"] is None and "nothing to stack" in res["reply"]


def test_bars_of_two_series_are_stacked(svc, store, mb, alice):  # noqa: F811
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
def test_a_correction_goes_to_the_new_chart_in_the_preview(svc, store, mb, alice):  # noqa: F811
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


def test_a_named_existing_chart_may_still_be_changed_while_a_preview_waits(svc, store, mb, alice):  # noqa: F811
    by_two = {"metric": "count", "group_by": ["city", "payment_mode"]}
    run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Orders by City and Payment", "display": "bar",
                                                           "table": "orders", "query": by_two}}]), Turn(text="ok"),
    ], "add a chart of orders by city split by payment mode")  # fmt: skip
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_change", "args": {"chart_id": 50, "field": "display", "new_value": "line"}}]),
        Turn(text="ok"),
    ], "make Avg by city a line chart, that one")  # fmt: skip
    assert res["proposal"] and res["proposal"]["chart_id"] == 50
    svc.reject(alice, res["proposal"]["id"])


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


def test_a_listed_request_never_gets_other_charts_and_says_what_is_left_out(svc, store, mb, alice):  # noqa: F811
    said = "add charts: orders by city, revenue by payment mode, and average delivery days per state"
    city = {"title": "Orders by City", "display": "bar", "table": "orders", "query": {"metric": "count", "group_by": ["city"]}}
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


def test_the_same_chart_twice_in_a_new_dashboard_is_refused(svc, store, mb, alice):  # noqa: F811
    c = {"title": "Orders by City", "display": "bar", "table": "orders", "query": {"metric": "count", "group_by": ["city"]}}
    _, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_dashboard", "args": {"name": "Ops", "charts": [c, dict(c, title="Orders by City 2")]}}]),
        Turn(text="ok"),
    ], "make a dashboard of orders by city")  # fmt: skip
    assert "same chart twice" in _errors(model)[0]


# ---------------------------------------------------------------- BUG-19
def test_data_called_missing_is_looked_up_and_named(svc, store, mb, alice):  # noqa: F811
    """QA T36: "the tables don't contain delivery dates"; kaggle.orders had two of them."""
    mb.metadata["tables"][0]["fields"] = FIELDS + [
        {"id": 90, "name": "delivered_date", "base_type": "type/Date"},
        {"id": 91, "name": "estimated_delivery_date", "base_type": "type/Date"}]  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [
        Turn(text="Sorry, the tables don't contain delivery dates or estimated delivery dates."),
        Turn(text="orders has delivered_date and estimated_delivery_date: late = delivered after estimated. "
                  "That needs a SQL chart; want me to plan one?"),
    ], "can you calculate if an order was delivered late (delivered date after the estimated date)?")  # fmt: skip
    note = model.results[0][0]["response"]["note"]
    assert "orders.delivered_date" in note and "orders.estimated_delivery_date" in note
    assert res["reply"].startswith("orders has delivered_date") and "recheck_data" in [s["tool"] for s in res["steps"]]


def test_a_true_no_is_left_alone(svc, store, mb, alice):  # noqa: F811
    res, model = run_agent(svc, store, alice, 4, [Turn(text="There is no delivery date column in this data.")],
                           "show late deliveries")  # fmt: skip
    assert model.results == [] and res["reply"].startswith("There is no delivery date")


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
    assert (A.off_list("propose_new_chart", chart, A.listed_items(T35)) is None) == ok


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


def test_a_yes_keeps_the_listed_charts(svc, store, mb, alice):  # noqa: F811
    """Live re-test: after "Would you like the dashboard with (late vs on time, ...)?" a "yes" built other charts.
    The list is the user's own (their earlier message), never one read out of the assistant's suggestions."""
    store.add_message(alice, 4, "user", T35)
    store.add_message(alice, 4, "assistant", "Would you like me to create it (orders delivered late vs. on time, "
                                             "average delivery days per state, and review score vs. late delivery)?")
    wrong = {"title": "Orders Delivered Late vs On Time", "display": "bar", "table": "orders",
             "query": {"metric": "count", "group_by": ["payment_mode"]}}  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_dashboard", "args": {"name": "Delivery", "charts": [wrong]}}]),
        Turn(text="Those three need date calculations, which a new dashboard cannot make."),
    ], "yes")  # fmt: skip
    assert "does not show" in _errors(model)[0] and res["proposal"] is None


def test_a_new_dashboard_request_never_changes_the_open_one(svc, store, mb, alice):  # noqa: F811
    """Live re-test: "I want a new dashboard ...: late vs on time, ..." added one SQL chart to the open dashboard."""
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_duplicate_chart", "args": {"chart_id": 41, "new_title": "Late vs On Time",
                                                                 "is_new_chart": True, "new_sql": "SELECT 1"}}]),
        Turn(text="Late vs on time needs SQL, which a new dashboard cannot hold. Add it here as a SQL chart?"),
    ], T35)  # fmt: skip
    assert "asked for a NEW dashboard" in _errors(model)[0] and res["proposal"] is None
