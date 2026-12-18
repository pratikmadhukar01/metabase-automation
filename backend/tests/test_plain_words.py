"""The user is a business reader (FEAT-5): they never hear how a chart is made (SQL, the query builder, joins) or a
column's code name, on any schema; charts only SQL can make are offered and built like any other; "that data is not
there" is checked against every table first."""

import re

from app.ai import agent, plain, tools
from app.ai.agent import Turn
from app.services.service import public
from tests.helpers import run_agent
from tests.test_build import build, mb  # noqa: F401  (the same fake Sales dashboard 4)
from tests.test_new_sql_chart import LATE, only_query_builder

NAMES = {"freight_value": "Freight Value", "product_category_name": "Product Category", "kaggle.products": "Products",
         "products": "Products", "order_purchase_timestamp": "Purchase Date"}  # fmt: skip
TECH = re.compile(r"\bSQL\b|query[- ]builder|\bjoin|\b[a-z]+_[a-z_]+\b", re.I)


def test_code_names_become_display_names_and_the_method_goes():
    said = plain.say('A new bar chart "Freight by Category": Average of freight_value by p.product_category_name, '
                     "top 10, joining kaggle.products on product_id = p.product_id, with its own SQL", NAMES)  # fmt: skip
    assert said == 'A new bar chart "Freight by Category": Average of Freight Value by Product Category, top 10, using Products'
    assert plain.say("The query builder cannot compare two dates. Shall I build it with SQL?", NAMES) == "Shall I build it?"
    assert plain.say("I see `order_purchase_timestamp` in the orders table.", NAMES) == "I see Purchase Date in the orders table."
    assert plain.say('A new scalar chart "Late Orders"', {}) == 'A new number chart "Late Orders"'


def test_an_unknown_code_name_reads_as_words_and_titles_and_numbers_stay():
    assert plain.say("Sum of delivery_days_late by seller_state", {}) == "Sum of Delivery Days Late by Seller State"
    assert plain.say('Renamed to "q3_sales_v2". Up 1.5 times, e.g. in v2.1.', {}) == 'Renamed to "q3_sales_v2". Up 1.5 times, e.g. in v2.1.'


def test_the_preview_never_shows_sql(svc, mb, alice):  # noqa: F811
    only_query_builder(mb)
    p = build(svc, alice, "propose_new_sql_chart", title="Late Deliveries", display="scalar", sql=LATE,
              explain="Orders delivered after the promised date.")  # fmt: skip
    shown = public(p)
    assert shown["own_data"] and "new_sql" not in shown and not TECH.search(shown["new"])
    sql_change = public(dict(p, kind="sql", old="SELECT 1", new="SELECT 2", explain="Only 2017"))
    assert sql_change["old"] == "What the chart shows now" and sql_change["new"] == "Only 2017"


def test_a_chart_only_sql_can_make_is_offered_and_a_yes_builds_it(svc, store, mb, alice):  # noqa: F811
    only_query_builder(mb)
    late = {"title": "Late Deliveries", "display": "scalar", "sql": LATE, "explain": "Orders delivered late."}
    res, _ = run_agent(svc, store, alice, 4, [Turn(calls=[{"name": "offer_charts", "args": {"charts": [late]}}]),
                                              Turn(text="ok")], "any ideas about deliveries?")  # fmt: skip
    assert "Late Deliveries" in res["reply"] and not TECH.search(res["reply"])
    store.add_message(alice, 4, "assistant", res["reply"])
    res, _ = run_agent(svc, store, alice, 4, [], "yes, please")  # built as offered, no model turn
    assert res["proposal"]["kind"] == "new_chart" and res["steps"][0]["tool"] == "propose_new_sql_chart"


def test_an_offered_sql_chart_gets_the_same_checks(svc, mb, alice):  # noqa: F811
    only_query_builder(mb)
    ctx = svc.context(alice, [4])
    bad = {"title": "Wipe", "display": "bar", "sql": "DELETE FROM orders", "explain": "x"}
    plain_one = {"title": "Plain", "display": "bar", "sql": "SELECT city, COUNT(*) FROM orders GROUP BY city",
                 "explain": "Orders per city."}  # fmt: skip
    out = tools.run_tool(ctx, "offer_charts", {"dashboard_id": 4, "charts": [bad, plain_one]})
    assert not out.get("can_build") and len(out["cannot_build"]) == 2


def test_an_offered_sql_chart_needs_sql_rights(svc, mb, alice):  # noqa: F811
    only_query_builder(mb)
    mb.databases[0]["native_permissions"] = "none"
    late = {"title": "Late", "display": "scalar", "sql": LATE, "explain": "Late orders."}
    out = tools.run_tool(svc.context(alice, [4]), "offer_charts", {"dashboard_id": 4, "charts": [late]})
    assert "does not let this user write SQL" in out["cannot_build"][0]["why"]


def test_data_is_checked_against_every_table_before_it_is_called_missing(svc, mb, alice):  # noqa: F811
    ctx = svc.context(alice, [4])
    out = tools.run_tool(ctx, "check_data", {"dashboard_id": 4, "things": ["city", "amount", "profit margin"]})
    assert "city" in out["found"] and out["missing"] == ["profit margin"]
    assert tools.run_tool(ctx, "check_data", {"dashboard_id": 99, "things": ["x"]})["error"]


def test_a_date_is_found_by_its_type_and_near_words_are_close(svc, mb, alice):  # noqa: F811
    # live: "the purchase date is not available" (the column is order_purchase_timestamp)
    mb.metadata["tables"][0]["fields"].append({"id": 95, "name": "order_purchase_timestamp", "base_type": "type/DateTime"})
    out = tools.run_tool(svc.context(alice, [4]), "check_data",
                         {"dashboard_id": 4, "things": ["purchase date", "order date", "payment status", "refund"]})  # fmt: skip
    assert "order_purchase_timestamp" in str(out["found"]["purchase date"])
    assert "created_at" in str(out["found"]["order date"])  # the orders table's own date
    assert "payment" in str(out["close"]["payment status"]) and out["missing"] == ["refund"]


def test_saying_data_is_missing_without_checking_goes_back_once(svc, store, mb, alice):  # noqa: F811
    res, model = run_agent(svc, store, alice, 4, [
        Turn(text="There is no city column in the data, so I cannot show that."),
        Turn(calls=[{"name": "check_data", "args": {"things": ["city"]}}]),
        Turn(text="Shall I add a chart of orders per city?"),
    ], "orders by city please")  # fmt: skip
    assert res["reply"] == "Shall I add a chart of orders per city?"
    assert [s["tool"] for s in res["steps"]][:2] == ["check_data_first", "check_data"]
    assert not agent.says_no_data("Your data access does not allow this calculation.")


def test_refusals_never_name_sql():
    assert "SQL" not in agent.NO_SQL_HERE and "admin" in agent.NO_SQL_HERE


def test_a_bare_chart_id_in_brackets_is_dropped():
    charts = [{"id": 3743, "name": "Revenue by Product Category"}]
    assert agent.scrub_reply("Would you like revenue by product category (3743) instead?", charts) == (
        "Would you like revenue by product category instead?")
    assert agent.scrub_reply("Up (2017) and (12) more", charts) == "Up (2017) and (12) more"  # not chart ids
