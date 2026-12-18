"""Editing the SQL of SQL charts, and new charts made from a SQL chart; also through the Gemini loop."""

import copy
import json

import pytest

from app import changes
from app.ai import tools
from app.ai.agent import Agent, Turn
from app.ai.tools import tables
from app.integrations import metabase as m
from app.integrations.shapes import native_sql
from app.services.service import public
from tests import fakes
from tests.helpers import FakeModel, call, expect

TAG = {"city": {"name": "city", "id": "t1", "type": "text", "display-name": "City"}}
SQL41 = (
    "SELECT DATE_TRUNC('month', created_at) AS month, SUM(amount) AS revenue "
    "FROM orders WHERE 1=1 [[AND city = {{city}}]] GROUP BY 1 ORDER BY 1;"
)
SQL42 = (
    "SELECT payment_mode, COUNT(*) AS orders_count, SUM(amount) AS revenue "
    "FROM orders WHERE 1=1 [[AND city = {{city}}]] GROUP BY 1 ORDER BY 3 DESC;"
)
SQL_NEW_SHAPE = "SELECT COUNT(*) AS n FROM orders WHERE 1=1 [[AND city = {{city}}]];"
TOP5 = SQL42.replace("ORDER BY 3 DESC;", "ORDER BY 3 DESC LIMIT 5;")
COUNT_SQL = "SELECT payment_mode, COUNT(*) AS orders_count FROM orders WHERE 1=1 [[AND city = {{city}}]] GROUP BY 1"
BASE = {41, 42, 43, 44, 60}
CITY_MAPPING = [{"parameter_id": "p1", "card_id": 42, "target": ["variable", ["template-tag", "city"]]}]


def classic(sql):
    return {"type": "native", "database": 2, "native": {"query": sql, "template-tags": copy.deepcopy(TAG)}}


def stages(sql):
    return {
        "database": 2,
        "lib/type": "mbql/query",
        "stages": [{"lib/type": "mbql.stage/native", "native": sql, "template-tags": [dict(TAG["city"])]}],
    }


def cols(*names):
    return [{"name": n} for n in names]


@pytest.fixture
def mb(monkeypatch):
    card = fakes.card
    cards = {
        41: card(
            41,
            "Trend",
            "bar",
            dataset_query=classic(SQL41),
            visualization_settings={"graph.dimensions": ["month"], "graph.metrics": ["revenue"]},
            result_metadata=cols("month", "revenue"),
        ),
        42: card(
            42,
            "By payment",
            "pie",
            dataset_query=classic(SQL42),
            result_metadata=cols("payment_mode", "orders_count", "revenue"),
        ),
        43: card(43, "Count (new shape)", "scalar", dataset_query=stages(SQL_NEW_SHAPE), result_metadata=cols("n")),
        44: card(
            44,
            "Query builder chart",
            "bar",
            dataset_query={"type": "query", "database": 2, "query": {"source-table": 5}},
        ),
        60: card(60, "Not yours", "bar", dataset_query=classic(SQL41)),
    }
    dashboards = {
        4: {
            "id": 4,
            "name": "Sales",
            "parameters": [],
            "dashcards": [fakes.dashcard(i, cid, row=i) for i, cid in ((1, 41), (2, 42), (3, 43), (4, 44))],
        },
        6: {"id": 6, "name": "Other", "parameters": [], "dashcards": [fakes.dashcard(9, 60, row=9)]},
    }
    metadata = {
        "tables": [
            {
                "name": "orders",
                "fields": [
                    {"name": "id", "base_type": "type/BigInteger"},
                    {"name": "amount", "base_type": "type/Float"},
                    {"name": "city", "base_type": "type/Text"},
                    {"name": "created_at", "base_type": "type/DateTime"},
                    {"name": "payment_mode", "base_type": "type/Text"},
                ],
            },
            # hidden by the Metabase admin: never listed or usable
            {
                "name": "secret_table",
                "visibility_type": "hidden",
                "fields": [{"name": "password", "base_type": "type/Text"}],
            },
            # not on the dashboard, but the user may see it in Metabase: usable, joins too
            {
                "name": "customers",
                "schema": "public",
                "fields": [{"name": "id", "base_type": "type/BigInteger"}, {"name": "city", "base_type": "type/Text"}],
            },
            # the same name in another schema: always named kaggle.customers
            {"name": "customers", "schema": "kaggle", "fields": [{"name": "customer_id", "base_type": "type/Text"}]},
        ]
    }
    return fakes.use(monkeypatch, fakes.FakeMetabase(cards, dashboards, metadata=metadata))


def ran(mb, card_id):
    """Was this chart's query run?"""
    return ("POST", f"/api/card/{card_id}/query") in mb.log


def test_preview_keeps_live_sql_and_test_runs_the_draft(svc, mb, alice, bob):
    p = svc.propose_sql(alice, 4, 42, TOP5, "Show only the top 5 payment modes", "show top 5")
    assert p["kind"] == "sql" and p["status"] == "pending" and p["draft_id"] in mb.cards
    assert native_sql(mb.cards[42]) == SQL42 and native_sql(mb.cards[p["draft_id"]]) == TOP5
    assert ran(mb, p["draft_id"]) and p["warnings"] == []
    pub = public(p)
    assert (
        pub["explain"] and "top 5" in pub["summary"] and pub["new"] == pub["explain"] and "SELECT" not in pub["old"]
    )  # never code
    assert svc.embed_token(alice, "question", p["draft_id"])
    expect(403, svc.embed_token, bob, "question", p["draft_id"])


def test_approve_saves_backup_changes_live_sql_keeps_variables(svc, store, mb, alice):
    p = svc.propose_sql(alice, 4, 42, TOP5, "top 5")
    out = svc.approve(alice, p["id"])
    assert out["status"] == "applied" and native_sql(mb.cards[42]) == TOP5
    assert mb.cards[42]["dataset_query"]["native"]["template-tags"] == TAG  # variables survive
    assert set(mb.cards) == BASE  # draft deleted
    (b,) = store.backups_for(p["id"])
    assert b["name"] == "sql_42" and b["state"]["dataset_query"]["native"]["query"] == SQL42


def test_undo_restores_and_refuses_if_changed_again(svc, mb, alice):
    p = svc.propose_sql(alice, 4, 42, TOP5, "top 5")
    svc.approve(alice, p["id"])
    svc.undo(alice, p["id"])
    assert native_sql(mb.cards[42]) == SQL42
    p2 = svc.propose_sql(alice, 4, 42, TOP5, "top 5")
    svc.approve(alice, p2["id"])
    mb.cards[42]["dataset_query"]["native"]["query"] = "SELECT 1 FROM orders WHERE 1=1 [[AND city = {{city}}]]"
    expect(409, svc.undo, alice, p2["id"])


def test_stale_sql_blocks_approve(svc, mb, alice):
    p = svc.propose_sql(alice, 4, 42, TOP5, "top 5")
    mb.cards[42]["dataset_query"]["native"]["query"] = SQL42 + " "
    expect(409, svc.approve, alice, p["id"])
    assert set(mb.cards) == BASE


def test_reject_deletes_the_draft(svc, mb, alice):
    p = svc.propose_sql(alice, 4, 42, TOP5, "top 5")
    svc.reject(alice, p["id"])
    assert set(mb.cards) == BASE and native_sql(mb.cards[42]) == SQL42


BAD_SQL = {
    "drop": "DROP TABLE orders",
    "two statements": "SELECT 1 FROM orders WHERE city={{city}}; DELETE FROM orders",
    "other table": "SELECT password FROM secret_table WHERE city={{city}}",
    "variable removed": "SELECT payment_mode FROM orders",
    "new variable": SQL42.replace("GROUP BY", "AND x = {{x}} GROUP BY"),
    "sleep": "SELECT pg_sleep(30) FROM orders WHERE city={{city}}",
    "empty": "   ",
}


@pytest.mark.parametrize("name", BAD_SQL)
def test_unsafe_sql_is_refused_before_anything_is_created(svc, mb, alice, name):
    expect(400, svc.propose_sql, alice, 4, 42, BAD_SQL[name], "x")
    assert set(mb.cards) == BASE


def test_other_users_dashboard_and_charts_refused(svc, mb, alice, bob):
    expect(403, svc.propose_sql, alice, 6, 60, TOP5, "x")  # a dashboard that is not Alice's
    expect(400, svc.propose_sql, alice, 4, 60, TOP5, "x")  # a chart that is not on her dashboard
    assert set(mb.cards) == BASE


def test_query_the_database_rejects_gives_a_friendly_error_and_no_draft(svc, mb, alice):
    msg = expect(400, svc.propose_sql, alice, 4, 42, SQL42.replace("payment_mode,", "BADCOL,"), "x")
    assert "does not run" in msg and "badcol" in msg and set(mb.cards) == BASE


def test_warnings_for_changed_columns_and_broken_chart_settings(svc, mb, alice):
    p = svc.propose_sql(alice, 4, 41, SQL41.replace("SUM(amount) AS revenue", "SUM(amount) AS total"), "rename")
    assert any("columns changed" in w for w in p["warnings"])
    assert any("revenue" in w and "settings" in w for w in p["warnings"])
    svc.reject(alice, p["id"])


def test_query_builder_chart_refused_and_newer_stages_shape_works(svc, mb, alice):
    assert "query builder" in expect(400, svc.propose_sql, alice, 4, 44, "SELECT 1", "x")
    p = svc.propose_sql(alice, 4, 43, SQL_NEW_SHAPE.replace("COUNT(*)", "COUNT(DISTINCT id)"), "distinct")
    svc.approve(alice, p["id"])
    assert "COUNT(DISTINCT id)" in mb.cards[43]["dataset_query"]["stages"][0]["native"]
    assert mb.cards[43]["dataset_query"]["stages"][0]["template-tags"] == [dict(TAG["city"])]
    svc.undo(alice, p["id"])
    assert native_sql(mb.cards[43]) == SQL_NEW_SHAPE


def test_gemini_reads_sql_and_columns_but_never_data_rows(svc, mb, alice):
    ctx = svc.context(alice, [4])
    assert tools.run_tool(ctx, "get_sql", {"chart_id": 42})["variables"] == ["city"]
    assert "query builder" in tools.run_tool(ctx, "get_sql", {"chart_id": 44})["error"]
    schema = tools.run_tool(ctx, "get_schema", {"dashboard_id": 4})
    # every table the user may see in Metabase, named as SQL names it; the hidden one never
    assert [t["table"] for t in schema["tables"]] == ["orders", "customers", "kaggle.customers"]
    assert {"name": "amount", "type": "Float"} in schema["tables"][0]["columns"]
    assert tools.run_tool(ctx, "get_schema", {"dashboard_id": 6})["error"]
    assert "rows" not in json.dumps(schema)


def test_gemini_refused_once_for_bad_sql_then_proposes_a_valid_query(svc, mb, alice):
    model = FakeModel(
        [
            call("get_sql", chart_id=42),
            call("get_schema", dashboard_id=4),
            call("propose_sql", chart_id=42, new_sql="DROP TABLE orders", explain="oops"),
            call("propose_sql", chart_id=42, new_sql=TOP5, explain="Top 5 payment modes"),
        ]
    )
    out = Agent(model).handle(svc, alice, 4, "show only top 5 payment modes")
    assert out["proposal"]["kind"] == "sql" and "Top 5" in out["reply"]
    assert "Only a SELECT" in model.results[2][0]["response"]["error"]  # Gemini was told why, then fixed it
    svc.reject(alice, out["proposal"]["id"])
    assert set(mb.cards) == BASE


def test_new_chart_from_sql_is_added_with_the_same_filter_wiring(svc, store, mb, alice):
    mb.dashboards[4]["dashcards"][1]["parameter_mappings"] = copy.deepcopy(CITY_MAPPING)
    live = copy.deepcopy(mb.dashboards[4]["dashcards"])
    script = [
        call(
            "propose_duplicate_chart",
            chart_id=42,
            new_title="Count of payment modes",
            new_display="bar",
            new_sql=COUNT_SQL,
            explain="Orders per payment mode",
        )
    ]
    q = Agent(FakeModel(script)).handle(svc, alice, 4, "add a new chart with count of payment modes")["proposal"]
    assert q["kind"] == "duplicate_chart" and q["new_sql"] == COUNT_SQL and mb.dashboards[4]["dashcards"] == live
    new_card = store.get_proposal(q["id"])["new_card_id"]
    assert native_sql(mb.cards[new_card]) == COUNT_SQL and mb.cards[new_card]["name"] == "Count of payment modes"
    assert mb.cards[new_card]["visualization_settings"] == {} and native_sql(mb.cards[42]) == SQL42
    draft_dc = next(x for x in mb.dashboards[q["draft_id"]]["dashcards"] if x["card_id"] == new_card)
    assert draft_dc["parameter_mappings"][0]["card_id"] == new_card
    assert draft_dc["parameter_mappings"][0]["parameter_id"] == "p1"
    svc.approve(alice, q["id"])
    assert new_card in mb.card_ids(4)
    svc.undo(alice, q["id"])
    assert new_card not in mb.cards and mb.card_ids(4) == [x["card_id"] for x in live]


def test_new_chart_with_bad_sql_or_query_builder_source_refused(svc, mb, alice):
    for bad_sql in ("DROP TABLE orders", "SELECT password FROM secret_table WHERE city={{city}}"):
        expect(400, svc.propose_duplicate_chart, alice, 4, 42, "x", None, "", bad_sql, "x")
    expect(400, svc.propose_duplicate_chart, alice, 4, 44, "x", None, "", "SELECT 1", "x")  # query-builder source
    assert set(mb.cards) == BASE


def test_new_chart_without_details_makes_gemini_ask_the_user(svc, mb, alice):
    expect(400, svc.propose_duplicate_chart, alice, 4, 42, "Payment Mode Distribution", "pie", "", None, None, True)
    assert set(mb.cards) == BASE
    model = FakeModel(
        [
            call(
                "propose_duplicate_chart",
                chart_id=42,
                new_title="Payment Mode Distribution",
                new_display="pie",
                is_new_chart=True,
            ),
            Turn(text="What should the new chart show? For example: orders per payment mode or revenue per city?"),
        ]
    )
    out = Agent(model).handle(svc, alice, 4, "can we add a new chart")
    assert out["proposal"] is None and "What should the new chart show" in out["reply"]
    assert "Do NOT guess" in model.results[0][0]["response"]["error"] and set(mb.cards) == BASE
    cp = svc.propose_duplicate_chart(alice, 4, 42, "Copy of payments", None, "")  # a plain copy still works
    svc.reject(alice, cp["id"])
    assert set(mb.cards) == BASE


def test_dashboard_with_dashboard_questions_uses_a_deep_draft_copy(svc, store, mb, alice):
    """Metabase refuses a shallow copy of a dashboard containing Dashboard Questions."""
    mb.dashboards[7] = {
        "id": 7,
        "name": "With dashboard questions",
        "parameters": [],
        "has_dq": True,
        "dashcards": [fakes.dashcard(20, 41, row=20), fakes.dashcard(21, 42, row=21, mappings=CITY_MAPPING)],
    }
    svc.access.grant(alice, 7, "With DQ")
    q = svc.propose_duplicate_chart(alice, 7, 42, "Count of payment modes", "bar", "", COUNT_SQL, "orders per mode")
    assert store.get_proposal(q["id"])["draft_deep"] and q["draft_id"] in mb.dashboards
    new_card = store.get_proposal(q["id"])["new_card_id"]
    assert new_card in mb.card_ids(q["draft_id"])
    svc.reject(alice, q["id"])
    assert set(mb.cards) == BASE and q["draft_id"] not in mb.dashboards  # draft AND its chart copies are gone
    lay = svc.propose_layout(alice, 7, 42, "move_to_top", "move up")
    assert store.get_proposal(lay["id"])["draft_deep"] and lay["draft_id"] in mb.dashboards
    svc.reject(alice, lay["id"])
    assert set(mb.cards) == BASE
    q = svc.propose_duplicate_chart(alice, 7, 42, "Count of payment modes", "bar", "", COUNT_SQL, "orders per mode")
    new_card = store.get_proposal(q["id"])["new_card_id"]
    svc.approve(alice, q["id"])
    assert set(mb.cards) == BASE | {new_card} and q["draft_id"] not in mb.dashboards  # only the new chart is kept
    assert new_card in mb.card_ids(7)
    svc.undo(alice, q["id"])
    assert set(mb.cards) == BASE


# ---------------------------------------------------------------- every table the user may see in Metabase
JOIN = (
    "SELECT c.city, COUNT(*) AS orders_count FROM orders o JOIN customers c ON c.id = o.id "
    "WHERE 1=1 [[AND o.city = {{city}}]] GROUP BY 1"
)


def test_sql_may_join_any_table_metabase_shows_the_user(svc, mb, alice):
    """Reported: a join to a table no chart used yet was refused. Metabase decides what may be read, not the
    dashboard."""
    p = svc.propose_sql(alice, 4, 42, JOIN, "orders by customer city")
    assert p["new"] == JOIN
    svc.reject(alice, p["id"])
    p = svc.propose_sql(alice, 4, 42, JOIN.replace("JOIN customers c", "JOIN kaggle.customers c"), "other schema")
    svc.reject(alice, p["id"])


@pytest.mark.parametrize("sql, words", [
    (JOIN.replace("customers c", "secret_table c"), "not one this user may see"),  # hidden in Metabase
    (JOIN.replace("customers c", "payroll c"), "not one this user may see"),  # Metabase does not show it
    (JOIN.replace("customers c", "hr.customers c"), "not one this user may see"),  # another schema, not shown
    (JOIN.replace("customers c", "otherdb.public.customers c"), "schema.table"),  # another database
    (JOIN.replace("customers c", "public.secret_table c"), "not one this user may see"),
])  # fmt: skip
def test_tables_metabase_does_not_show_are_refused(svc, mb, alice, sql, words):
    assert words in expect(400, svc.propose_sql, alice, 4, 42, sql, "x")
    assert set(mb.cards) == BASE


def test_no_sql_where_metabase_does_not_let_the_user_write_sql(svc, mb, alice):
    mb.databases[0]["native_permissions"] = "none"
    assert "does not let this user write SQL" in expect(400, svc.propose_sql, alice, 4, 42, TOP5, "x")
    ctx = svc.context(alice, [4])
    assert "does not let this user write SQL" in tools.run_tool(ctx, "get_schema", {"dashboard_id": 4})["error"]
    assert "does not let this user write SQL" in expect(
        400, svc.propose_duplicate_chart, alice, 4, 42, "x", None, "", TOP5, "x"
    )
    assert set(mb.cards) == BASE


def test_a_database_metabase_does_not_show_gives_no_tables(svc, mb, alice):
    mb.databases = []  # the user has no access to it in Metabase
    assert expect(400, svc.propose_sql, alice, 4, 42, TOP5, "x")
    ctx = svc.context(alice, [4])
    assert tools.run_tool(ctx, "get_schema", {"dashboard_id": 4})["error"]


def test_many_tables_come_as_names_then_columns_on_request(svc, mb, alice):
    mb.metadata["tables"] += [
        {"name": f"t{i}", "fields": [{"name": f"c{j}", "base_type": "type/Text"} for j in range(30)]} for i in range(20)
    ]
    ctx = svc.context(alice, [4])
    out = tools.run_tool(ctx, "get_schema", {"dashboard_id": 4})
    assert "call again" in out["note"] and {"table": "t3", "columns": 30} in out["tables"]
    out = tools.run_tool(ctx, "get_schema", {"dashboard_id": 4, "tables": ["t3", "kaggle.customers", "nope"]})
    assert [t["table"] for t in out["tables"]] == ["t3", "kaggle.customers"] and out["unknown"] == ["nope"]


# What the user may do with the data comes from Metabase's permission graph and their groups ("Create queries")


def test_query_builder_only_group_gets_no_sql_but_can_still_build_charts(svc, mb, alice):
    mb.rights[1]["create-queries"] = "query-builder"  # what Metabase's "All Users" often has: no SQL
    ctx = svc.context(alice, [4])
    assert "does not let this user write SQL" in tools.run_tool(ctx, "get_schema", {"dashboard_id": 4})["error"]
    assert "does not let this user write SQL" in expect(400, svc.propose_sql, alice, 4, 42, TOP5, "x")
    assert "orders" in [t["table"] for t in tools.run_tool(ctx, "get_tables", {"dashboard_id": 4})["tables"]]
    assert set(mb.cards) == BASE


def test_sql_rights_per_schema_never_allow_sql(svc, mb, alice):
    mb.rights[1]["create-queries"] = {"public": "query-builder-and-native", "kaggle": "no"}  # Metabase: never SQL
    ctx = svc.context(alice, [4])
    assert "does not let this user write SQL" in expect(400, svc.propose_sql, alice, 4, 42, TOP5, "x")
    names = [t["table"] for t in tools.run_tool(ctx, "get_tables", {"dashboard_id": 4})["tables"]]
    assert "orders" in names and "kaggle.customers" not in names  # no queries at all on schema kaggle


@pytest.mark.parametrize("rights", [
    {"view-data": "blocked", "create-queries": "query-builder-and-native"},
    {"view-data": "unrestricted", "create-queries": "no"},
])  # fmt: skip
def test_no_query_rights_means_no_tables(svc, mb, alice, rights):
    mb.rights[1] = rights
    ctx = svc.context(alice, [4])
    assert tools.run_tool(ctx, "get_tables", {"dashboard_id": 4}).get("tables") in (None, [])
    assert expect(400, svc.propose_sql, alice, 4, 42, TOP5, "x")


def test_the_best_of_the_users_groups_counts_and_admins_may_do_all(svc, mb, alice):
    mb.rights = {1: {"view-data": "unrestricted", "create-queries": "no"},
                 7: {"view-data": "unrestricted", "create-queries": "query-builder-and-native"}}  # fmt: skip
    mb.user["group_ids"] = [1, 7]
    assert svc.propose_sql(alice, 4, 42, TOP5, "x")["status"] == "pending"
    tables._cache.clear()
    mb.rights, mb.user["is_superuser"] = {}, True
    assert svc.propose_sql(alice, 4, 42, TOP5, "x")["status"] == "pending"


def test_permission_graph_unreadable_falls_back_to_what_metabase_says_about_sql(svc, mb, alice, monkeypatch):
    def refuse(database_id):
        raise m.NotAllowed("403")

    monkeypatch.setattr(m, "query_permissions", refuse)
    assert svc.propose_sql(alice, 4, 42, TOP5, "x")["status"] == "pending"  # native_permissions "write"
    tables._cache.clear()
    mb.databases[0]["native_permissions"] = "none"
    assert "does not let this user write SQL" in expect(400, svc.propose_sql, alice, 4, 42, TOP5, "x")


def test_metabase_refusing_the_preview_says_it_is_a_permission(svc, mb, alice, monkeypatch):
    def refuse(*a, **k):
        raise m.NotAllowed("PUT /api/card/1 -> HTTP 403: You cannot save this Question")

    monkeypatch.setattr(changes, "preview", refuse)
    msg = expect(403, svc.propose_sql, alice, 4, 42, TOP5, "x")
    assert "permissions do not allow writing SQL" in msg and "HTTP" not in msg


def test_sql_preview_of_a_dashboard_question_stays_off_the_live_dashboard(svc, mb, alice):
    """BUG-54 for SQL charts: the test-run draft must not appear on the dashboard."""
    mb.cards[42]["dashboard_id"] = 4
    before = [dc.get("card_id") for dc in mb.dashboards[4]["dashcards"]]
    p = svc.propose_sql(alice, 4, 42, TOP5, "top 5")
    assert not mb.cards[p["draft_id"]].get("dashboard_id")
    assert [dc.get("card_id") for dc in mb.dashboards[4]["dashcards"]] == before


def test_sql_on_the_namesake_of_the_dashboards_table_is_refused(svc, mb, alice):
    """BUG-47 for SQL: the dashboard reads public 'customers' through a chart; SQL on kaggle.customers (or the
    other way round) is a different data set and needs the user to name it."""
    mb.cards[42]["dataset_query"] = copy.deepcopy(mb.cards[42]["dataset_query"])
    mb.cards[42]["dataset_query"]["native"]["query"] = JOIN  # reads orders and public customers
    other = JOIN.replace("JOIN customers c", "JOIN kaggle.customers c")
    err = expect(400, svc.propose_sql, alice, 4, 42, other, "x")
    assert "not the table this dashboard uses" in err and "kaggle.customers" in err
