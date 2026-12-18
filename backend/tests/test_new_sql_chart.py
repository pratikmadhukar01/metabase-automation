"""A new chart from its own SQL, for what the query builder cannot do, on a dashboard with no SQL chart (live:
"late deliveries" was offered in SQL, then refused); and a question never rewrites an existing chart (live: "How many
orders were placed each month in 2017?" rewrote and renamed "Revenue by Month")."""

from app.ai import agent
from app.ai.tools.context import Context  # noqa: F401
from app.services.service import public
from tests.helpers import expect, run_agent
from tests.test_build import build, mb  # noqa: F401  (the same fake Sales dashboard 4)
from tests.test_bundle import calls

LATE = "SELECT COUNT(*) AS late_orders FROM orders WHERE delivered_at > estimated_at"


def only_query_builder(mb):
    """Dashboard 4 with its SQL charts taken off: only the query-builder chart 50 is left."""
    mb.dashboards[4]["dashcards"] = [dc for dc in mb.dashboards[4]["dashcards"] if dc["card_id"] == 50]


def test_a_sql_chart_from_scratch_on_a_dashboard_without_sql_charts(svc, store, mb, alice):
    only_query_builder(mb)
    p = build(svc, alice, "propose_new_sql_chart", title="Late Deliveries", display="scalar", sql=LATE,
              explain="Orders delivered after the promised date.")  # fmt: skip
    card = mb.cards[p["new_card_id"]]
    assert card["dataset_query"]["type"] == "native" and card["dataset_query"]["native"]["query"] == LATE
    assert public(p)["new"].startswith('A new number chart "Late Deliveries"') and "SQL" not in public(p)["new"]
    assert p["focus"] and p["focus"][0]["after"] == card["id"]  # previewed on its own
    svc.approve(alice, p["id"])
    assert card["id"] in mb.card_ids(4)
    svc.undo(alice, p["id"])
    assert card["id"] not in mb.cards


def test_the_sql_is_checked(svc, mb, alice):
    only_query_builder(mb)
    assert "SELECT" in expect(400, build, svc, alice, "propose_new_sql_chart", title="X", display="bar",
                              sql="DELETE FROM orders")  # fmt: skip
    assert "title" in expect(400, build, svc, alice, "propose_new_sql_chart", title="", display="bar", sql=LATE)
    assert "chart type" in expect(400, build, svc, alice, "propose_new_sql_chart", title="X", display="map", sql=LATE)


def test_no_sql_permission_is_said_plainly(svc, mb, alice):
    only_query_builder(mb)
    mb.databases[0]["native_permissions"] = "none"
    assert "does not let this user write SQL" in expect(
        400, build, svc, alice, "propose_new_sql_chart", title="X", display="bar", sql=LATE
    )


def test_a_sql_offer_stays_when_a_sql_chart_can_be_made(svc, store, mb, alice):
    """Live: the offer was kept, the yes then refused. Now it can be built, so the offer is honest."""
    only_query_builder(mb)
    assert agent.can_make_sql(svc.context(alice, [4]), 4)


def test_no_sql_offer_without_sql_permission(svc, store, mb, alice):
    only_query_builder(mb)
    mb.databases[0]["native_permissions"] = "none"
    assert not agent.can_make_sql(svc.context(alice, [4]), 4)


def test_a_question_never_rewrites_or_renames_a_chart_it_shares_a_word_with(svc, store, mb, alice):
    mb.cards[50]["name"] = "Revenue by Month"
    rewrite = calls(
        ("propose_query", {"chart_id": 50, "query": {"metric": "count", "group_by": ["payment_mode"]}}),
        ("propose_change", {"chart_id": 50, "field": "name", "new_value": "Orders by Month (2017)"}),
    )
    out, model = run_agent(svc, store, alice, 4, [rewrite], "How many orders were placed each month in 2017?")
    assert out["proposal"] is None
    errors = [r["response"].get("error") or "" for r in model.results[0]]
    assert all('did not ask to change "Revenue by Month"' in e for e in errors)
    assert "propose_new_chart" in errors[0] and "propose_new_sql_chart" in errors[0]


def test_a_change_that_names_a_word_of_the_chart_still_works(svc, store, mb, alice):
    mb.cards[50]["name"] = "Revenue by Month"
    rename = calls(("propose_change", {"chart_id": 50, "field": "name", "new_value": "Monthly revenue"}))
    out, _ = run_agent(svc, store, alice, 4, [rename], "rename the revenue chart to Monthly revenue")
    assert out["proposal"] and out["proposal"]["new"] == "Monthly revenue"
    out, _ = run_agent(svc, store, alice, 4, [rename], "change revenue by month to monthly revenue")
    assert out["proposal"]


def test_unasked_chart_rules():
    class Ctx:
        thread = last_reply = last_ask = ""

    charts = [{"id": 1, "name": "Revenue by Month", "display": "line"}]
    asks = {
        "How many orders were placed each month in 2017?": False,
        "show me orders per month": False,
        "add a chart of orders per month": False,
        "make the revenue by month chart green": True,
        "change Revenue by Month to count orders": True,
        "only 2017 in the monthly revenue": True,
        "make the line show only 2017": True,
    }
    for said, allowed in asks.items():
        assert (agent.unasked_chart(Ctx(), 1, said, charts) is None) is allowed, said


def test_a_plain_chart_is_never_made_in_sql(svc, mb, alice):
    """Live: "total payment value by payment method" (one table, a sum by type) was built in SQL, which does not follow
    the dashboard's filters."""
    only_query_builder(mb)
    plain = "SELECT payment_mode, SUM(amount) AS total FROM orders WHERE city = 'Pune' GROUP BY payment_mode ORDER BY 2 DESC"
    assert "propose_new_chart instead" in expect(400, build, svc, alice, "propose_new_sql_chart", title="X",
                                                 display="bar", sql=plain)  # fmt: skip


def test_what_needs_sql():
    from app.safety.sqlcheck import builder_could_do

    assert builder_could_do("SELECT payment_type, SUM(payment_value) FROM kaggle.order_payments GROUP BY 1")
    assert builder_could_do("SELECT COUNT(*) FROM orders WHERE status = 'late' LIMIT 10")
    for needs_sql in (
        "SELECT COUNT(*) FROM orders WHERE delivered_at > estimated_at",  # two columns compared
        "SELECT state, AVG(CAST(delivered_at AS DATE) - CAST(bought_at AS DATE)) FROM orders GROUP BY 1",
        "SELECT c.state, COUNT(*) FROM orders o JOIN customers c ON o.customer_id = c.id GROUP BY 1",
        "SELECT AVG(n) FROM (SELECT order_id, COUNT(*) AS n FROM items GROUP BY 1) t",
        "SELECT SUM(price * quantity) FROM items",
        "SELECT SUM(CASE WHEN late THEN 1 ELSE 0 END) FROM orders",
        "SELECT COUNT(DISTINCT customer_id) FROM orders",
    ):
        assert not builder_could_do(needs_sql), needs_sql
