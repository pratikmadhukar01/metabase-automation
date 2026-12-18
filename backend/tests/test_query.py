"""Editing the data of query-builder charts: the simple description <-> Metabase query, preview, approve, undo,
and the Gemini loop. Real Metabase was used once to confirm every built query runs; here it is the fake."""

import copy
import json

import pytest

from app.ai import tools
from app.ai.agent import Turn
from app.integrations import mbql
from app.services.service import public
from tests import fakes
from tests.helpers import call, expect, run_agent

FIELDS = [
    {"id": 72, "name": "id", "base_type": "type/Integer"},
    {"id": 73, "name": "city", "base_type": "type/Text"},
    {"id": 74, "name": "payment_mode", "base_type": "type/Text"},
    {"id": 75, "name": "amount", "base_type": "type/Decimal"},
    {"id": 76, "name": "created_at", "base_type": "type/Date"},
]


CUSTOMERS = [
    {"id": 90, "name": "id", "base_type": "type/Integer"},
    {"id": 91, "name": "name", "base_type": "type/Text"},
    {"id": 92, "name": "city", "base_type": "type/Text"},
]
ORDERS_WITH_CUSTOMER = FIELDS + [{"id": 77, "name": "customer_id", "base_type": "type/Integer"}]
TABLES = {9: ("orders", FIELDS), 10: ("customers", CUSTOMERS), 12: ("kaggle.sellers", CUSTOMERS)}


def lookup(key):
    """Tables by id or name, as the app's lookups give them."""
    for tid, (name, fields) in TABLES.items():
        if key == tid or str(key).lower() == name:
            return {"table_id": tid, "name": name, "fields": fields}
    return None


def ref(fid, **extra):
    return ["field", {"lib/uuid": f"u{fid}", "base-type": "type/Text", **extra}, fid]


# chart 128 as the real Metabase saved it: average amount by city, four cities
LIVE_QUERY = {
    "lib/type": "mbql/query",
    "database": 2,
    "stages": [
        {
            "lib/type": "mbql.stage/mbql",
            "source-table": 9,
            "aggregation": [["avg", {"lib/uuid": "a1"}, ref(75)]],
            "breakout": [ref(73)],
            "filters": [["in", {"lib/uuid": "f1"}, ref(73), "Bengaluru", "Delhi", "Mumbai", "Pune"]],
        }
    ],
}
OLD_TEXT = "Average of amount by city, where city is Bengaluru, Delhi, Mumbai or Pune"
TOP2 = {
    "metric": "sum",
    "column": "amount",
    "group_by": ["city"],
    "sort": {"by": "metric", "direction": "desc"},
    "limit": 2,
}
BASE = {50, 51, 52}
SQL_QUERY = {"type": "native", "database": 2, "native": {"query": "SELECT city FROM orders"}}


@pytest.fixture
def mb(monkeypatch):
    card = fakes.card
    cards = {
        50: card(50, "Avg by city", "row", dataset_query=copy.deepcopy(LIVE_QUERY),
                 visualization_settings={"graph.dimensions": ["city"], "graph.metrics": ["avg"]},
                 result_metadata=[{"name": "city"}, {"name": "avg"}]),
        51: card(51, "SQL chart", "bar", dataset_query=SQL_QUERY),
        52: card(52, "Joined", "bar", dataset_query={"lib/type": "mbql/query", "database": 2, "stages": [
            {"lib/type": "mbql.stage/mbql", "source-table": 9, "joins": [{"x": 1}]}]}),
    }  # fmt: skip
    dashboards = {
        4: {"id": 4, "name": "Sales", "parameters": [],
            "dashcards": [fakes.dashcard(i, cid, row=i) for i, cid in ((1, 50), (2, 51), (3, 52))]},
        6: {"id": 6, "name": "Other", "parameters": [], "dashcards": []},
    }  # fmt: skip
    metadata = {"tables": [{"id": 9, "name": "orders", "fields": FIELDS},
                           {"id": 10, "name": "customers", "fields": CUSTOMERS},
                           {"id": 11, "name": "payroll", "visibility_type": "hidden", "fields": CUSTOMERS}]}  # fmt: skip
    return fakes.use(monkeypatch, fakes.FakeMetabase(cards, dashboards, metadata=metadata))


# ---------------------------------------------------------------- the translator
def test_reads_a_real_saved_chart_into_plain_terms():
    spec = mbql.read(LIVE_QUERY, FIELDS)
    assert spec == {
        "metric": "avg",
        "column": "amount",
        "group_by": [{"column": "city"}],
        "filters": [{"column": "city", "op": "=", "values": ["Bengaluru", "Delhi", "Mumbai", "Pune"]}],
        "sort": None,
        "limit": None,
    }
    assert mbql.describe(spec) == OLD_TEXT


ROUND_TRIPS = {
    "top 2 by sum": TOP2,
    "count by month": {"metric": "count", "group_by": [{"column": "created_at", "unit": "month"}]},
    "count by weekday": {"metric": "count", "group_by": [{"column": "created_at", "unit": "day-of-week"}]},  # BUG-75
    "sum by hour of day": {"metric": "sum", "column": "amount", "group_by": [{"column": "created_at", "unit": "hour-of-day"}]},
    "last 30 days": {"metric": "count", "filters": [{"column": "created_at", "op": "last", "values": [30], "unit": "day"}]},
    "this year": {"metric": "count", "filters": [{"column": "created_at", "op": "this", "unit": "year"}]},
    "between": {"metric": "avg", "column": "amount", "filters": [{"column": "amount", "op": "between", "values": [1, 9]}]},
    "not two cities": {"metric": "max", "column": "amount", "group_by": ["city"],
                       "filters": [{"column": "city", "op": "!=", "values": ["Delhi", "Pune"]}]},
    "rows contains": {"metric": "rows", "filters": [{"column": "city", "op": "contains", "values": ["mum"]}], "limit": 3},
    "sort by group": {"metric": "distinct", "column": "payment_mode", "group_by": ["city"],
                      "sort": {"by": "city", "direction": "asc"}},
}  # fmt: skip


@pytest.mark.parametrize("name", ROUND_TRIPS)
def test_built_query_reads_back_the_same(name):
    spec = mbql.check(ROUND_TRIPS[name], FIELDS)
    built = mbql.build(spec, 9, 2, FIELDS)
    assert built["stages"][0]["source-table"] == 9 and built["database"] == 2
    assert mbql.read(built, FIELDS) == spec


BAD = {
    "unknown column": ({"metric": "sum", "column": "price"}, "Unknown column 'price'"),
    "sum of text": ({"metric": "sum", "column": "city"}, "not a number"),
    "unknown metric": ({"metric": "median", "column": "amount"}, "Unknown metric"),
    "three groups": ({"metric": "count", "group_by": ["city", "payment_mode", "id"]}, "at most 2"),
    "rows grouped": ({"metric": "rows", "group_by": ["city"]}, "needs a metric"),
    "text number filter": (
        {"metric": "count", "filters": [{"column": "amount", "op": ">", "values": ["lots"]}]}, "must be numbers"
    ),
    "last on text": ({"metric": "count", "filters": [{"column": "city", "op": "last", "values": [3]}]}, "only works on date"),
    "between one value": ({"metric": "count", "filters": [{"column": "amount", "op": "between", "values": [1]}]}, "exactly two"),
    "huge limit": ({"metric": "count", "group_by": ["city"], "limit": 10**6}, "limit must be between"),
    "sort other column": ({"metric": "count", "group_by": ["city"], "sort": {"by": "amount"}}, "group-by"),
    "not an object": ("top 5 please", "must be an object"),
}  # fmt: skip


@pytest.mark.parametrize("name", BAD)
def test_mistakes_are_explained(name):
    spec, words = BAD[name]
    with pytest.raises(mbql.QueryError, match=words):
        mbql.check(spec, FIELDS)


def test_advanced_queries_are_not_read():
    joined = copy.deepcopy(LIVE_QUERY)
    joined["stages"][0]["joins"] = [{}]
    two_steps = copy.deepcopy(LIVE_QUERY)
    two_steps["stages"].append({"lib/type": "mbql.stage/mbql"})
    custom = copy.deepcopy(LIVE_QUERY)
    custom["stages"][0]["aggregation"] = [["sum", {"lib/uuid": "x"}, ["power", {}, ref(75), 2]]]
    for q in (joined, two_steps, custom):
        assert mbql.read(q, FIELDS) is None
    plus = copy.deepcopy(LIVE_QUERY)  # + - * / are calculations it can show and change
    plus["stages"][0]["aggregation"] = [["sum", {"lib/uuid": "x"}, ["+", {}, ref(75), 1]]]
    assert mbql.read(plus, FIELDS)["formula"].endswith(" + 1")


# ---------------------------------------------------------------- preview / approve / undo
def test_preview_runs_a_draft_and_keeps_the_live_chart(svc, mb, alice, bob):
    p = svc.propose_query(alice, 4, 50, TOP2, "Top 2 cities by total amount", "top 2 cities")
    assert p["kind"] == "query" and p["status"] == "pending" and p["draft_id"] in mb.cards
    assert mb.cards[50]["dataset_query"] == LIVE_QUERY  # live chart untouched
    draft = mb.cards[p["draft_id"]]
    assert mbql.describe(mbql.read(draft["dataset_query"], FIELDS)) == "Sum of amount by city, top 2"
    assert draft["visualization_settings"] == {"graph.dimensions": ["city"], "graph.metrics": ["sum"]}
    assert ("POST", f"/api/card/{p['draft_id']}/query") in mb.log
    pub = public(p)
    assert pub["old"] == OLD_TEXT and pub["new"] == "Sum of amount by city, top 2" and "top 2" in pub["summary"]
    assert svc.embed_token(alice, "question", p["draft_id"])
    expect(403, svc.embed_token, bob, "question", p["draft_id"])


def test_approve_backs_up_then_undo_restores(svc, store, mb, alice):
    p = svc.propose_query(alice, 4, 50, TOP2, "top 2")
    assert svc.approve(alice, p["id"])["status"] == "applied"
    assert mbql.read(mb.cards[50]["dataset_query"], FIELDS)["limit"] == 2
    assert mb.cards[50]["visualization_settings"]["graph.metrics"] == ["sum"]
    assert set(mb.cards) == BASE  # draft deleted
    (b,) = store.backups_for(p["id"])
    assert b["name"] == "query_50" and b["state"]["dataset_query"] == LIVE_QUERY
    svc.undo(alice, p["id"])
    assert mb.cards[50]["dataset_query"] == LIVE_QUERY
    assert mb.cards[50]["visualization_settings"]["graph.metrics"] == ["avg"]


def test_stale_chart_blocks_approve_and_undo(svc, mb, alice):
    p = svc.propose_query(alice, 4, 50, TOP2, "top 2")
    mb.cards[50]["dataset_query"]["stages"][0]["filters"][0].append("Chennai")  # someone edits it meanwhile
    expect(409, svc.approve, alice, p["id"])
    assert set(mb.cards) == BASE
    mb.cards[50]["dataset_query"] = copy.deepcopy(LIVE_QUERY)
    p2 = svc.propose_query(alice, 4, 50, TOP2, "top 2")
    svc.approve(alice, p2["id"])
    mb.cards[50]["dataset_query"]["stages"][0]["limit"] = 9
    expect(409, svc.undo, alice, p2["id"])


def test_reject_deletes_the_draft(svc, mb, alice):
    p = svc.propose_query(alice, 4, 50, TOP2, "top 2")
    svc.reject(alice, p["id"])
    assert set(mb.cards) == BASE and mb.cards[50]["dataset_query"] == LIVE_QUERY


def test_warning_when_the_new_query_returns_nothing(svc, mb, alice):
    mb.rows = 0
    p = svc.propose_query(alice, 4, 50, TOP2, "top 2")
    assert any("no rows" in w for w in p["warnings"])


def test_refusals_create_nothing(svc, mb, alice):
    assert "price" in expect(400, svc.propose_query, alice, 4, 50, {"metric": "sum", "column": "price"})
    assert "same query" in expect(400, svc.propose_query, alice, 4, 50, mbql.read(LIVE_QUERY, FIELDS))
    assert "SQL" in expect(400, svc.propose_query, alice, 4, 51, TOP2)
    assert "advanced" in expect(400, svc.propose_query, alice, 4, 52, TOP2)
    expect(403, svc.propose_query, alice, 6, 50, TOP2)  # not her dashboard
    assert set(mb.cards) == BASE and not mb.writes


# ---------------------------------------------------------------- through the Gemini loop
def test_gemini_reads_then_proposes(svc, store, mb, alice):
    script = [
        call("get_query", chart_id=50),
        call("propose_query", chart_id=50, query=TOP2, explain="Only the top 2 cities"),
        Turn(text="Here is the change: only the top 2 cities. Approve it to apply."),
    ]
    out, model = run_agent(svc, store, alice, 4, script, "show only top 2 cities by total amount", version="v1")
    read = model.results[0][0]["response"]
    assert read["in_words"] == OLD_TEXT and {"name": "amount", "kind": "number"} in read["columns"]
    assert "data" not in read and set(read) == {"id", "name", "query", "in_words", "columns", "joins"}  # no rows
    assert out["proposal"]["kind"] == "query" and out["proposal"]["new"] == "Sum of amount by city, top 2"
    assert {"get_query", "propose_query"} <= {d["name"] for d in model.declarations}


def test_v2_prompt_offers_the_tools(svc, store, mb, alice):
    _, model = run_agent(svc, store, alice, 4, [Turn(text="ok")], "hi", version="v2")
    assert {"get_query", "propose_query"} <= {d["name"] for d in model.declarations}
    assert "query-builder" in model.system and "propose_query" in model.system


def test_tool_refuses_charts_of_other_dashboards(svc, mb, alice):
    ctx = svc.context(alice, [4])
    assert "not on one of the user's dashboards" in tools.run_tool(ctx, "get_query", {"chart_id": 999})["error"]


# ---------------------------------------------------------------- common wording is accepted (no extra Gemini round)
@pytest.mark.parametrize("by", ["metric", "sum", "total", "value", "amount", "SUM"])
def test_sort_by_the_metric_in_any_usual_words(by):
    spec = mbql.check(
        {"metric": "sum", "column": "amount", "group_by": ["city"], "sort": {"by": by}, "limit": 5}, FIELDS
    )
    assert spec["sort"] == {"by": "metric", "direction": "desc"}


def test_sorting_by_a_group_by_column_still_works_and_others_are_refused():
    q = {"metric": "sum", "column": "amount", "group_by": ["city"]}
    assert mbql.check(dict(q, sort={"by": "city", "direction": "asc"}), FIELDS)["sort"]["by"] == "city"
    with pytest.raises(mbql.QueryError, match="group-by"):
        mbql.check(dict(q, sort={"by": "payment_mode"}), FIELDS)


@pytest.mark.parametrize(
    "flt",
    [
        {"column": "created_at", "op": "past", "values": ["90"], "unit": "days"},
        {"column": "created_at", "op": "previous", "values": [90], "unit": "Day"},
        {"column": "created_at", "op": "last", "value": 90, "unit": "daily"},
    ],
)
def test_last_90_days_in_any_usual_words(flt):
    spec = mbql.check({"metric": "count", "filters": [flt]}, FIELDS)
    assert spec["filters"] == [{"column": "created_at", "op": "last", "values": [90], "unit": "day"}]


def test_plural_group_units_and_clear_messages():
    assert (
        mbql.check({"metric": "count", "group_by": [{"column": "created_at", "unit": "weeks"}]}, FIELDS)["group_by"][0][
            "unit"
        ]
        == "week"
    )
    with pytest.raises(mbql.QueryError, match="fortnight"):
        mbql.check({"metric": "count", "group_by": [{"column": "created_at", "unit": "fortnight"}]}, FIELDS)
    with pytest.raises(mbql.QueryError, match=r"The sum needs a column \(add \"column\"\)"):
        mbql.check({"metric": "sum", "group_by": ["city"]}, FIELDS)


@pytest.mark.parametrize("unit", ["90days", "90 days", "90day"])
def test_the_number_inside_the_unit(unit):
    spec = mbql.check({"metric": "count", "filters": [{"column": "created_at", "op": "past", "unit": unit}]}, FIELDS)
    assert spec["filters"][0]["values"] == [90] and spec["filters"][0]["unit"] == "day"


# ---------------------------------------------------------------- joins (another table's columns, no SQL needed)
BY_CUSTOMER = {
    "metric": "sum",
    "column": "amount",
    "group_by": [{"column": "customers.name"}],
    "sort": {"by": "metric", "direction": "desc"},
    "limit": 10,
    "joins": [{"table": "customers", "left": "customer_id", "right": "id"}],
}


def test_a_join_reads_back_the_same_and_uses_metabases_join_format():
    spec = mbql.check(BY_CUSTOMER, ORDERS_WITH_CUSTOMER, lookup)
    assert spec["joins"] == [{"table": "customers", "table_id": 10, "alias": "customers", "left": "customer_id",
                              "right": "id"}]  # fmt: skip
    q = mbql.build(spec, 9, 2, ORDERS_WITH_CUSTOMER, lookup)
    (j,) = q["stages"][0]["joins"]
    assert j["alias"] == "customers" and j["strategy"] == "left-join" and j["fields"] == "none"
    assert j["stages"] == [{"lib/type": "mbql.stage/mbql", "source-table": 10}]
    cond = j["conditions"][0]
    assert cond[0] == "=" and cond[2][2] == 77 and cond[3][2] == 90 and cond[3][1]["join-alias"] == "customers"
    assert q["stages"][0]["breakout"][0][1]["join-alias"] == "customers"
    assert mbql.read(q, ORDERS_WITH_CUSTOMER, lookup) == spec
    assert mbql.read(q, ORDERS_WITH_CUSTOMER) is None  # a join cannot be read without knowing the other table
    assert mbql.describe(spec) == (
        "Sum of amount by customers.name, top 10, joining customers on customer_id = customers.id"
    )


def test_joined_columns_work_in_filters_and_a_plain_name_is_found_when_only_one_table_has_it():
    spec = mbql.check(
        {"metric": "count", "group_by": ["name"], "filters": [{"column": "customers.city", "op": "=", "values": ["Pune"]}],
         "joins": [{"table": "customers", "left": "customer_id", "right": "id"}]},
        ORDERS_WITH_CUSTOMER, lookup,
    )  # fmt: skip
    assert spec["group_by"] == [{"column": "customers.name"}] and spec["filters"][0]["column"] == "customers.city"
    q = mbql.build(spec, 9, 2, ORDERS_WITH_CUSTOMER, lookup)
    assert q["stages"][0]["filters"][0][2][1]["join-alias"] == "customers"
    assert mbql.read(q, ORDERS_WITH_CUSTOMER, lookup) == spec
    rows = mbql.check(dict(spec, metric="rows", group_by=[]), ORDERS_WITH_CUSTOMER, lookup)
    assert mbql.build(rows, 9, 2, ORDERS_WITH_CUSTOMER, lookup)["stages"][0]["joins"][0]["fields"] == "all"


def test_a_chained_join_and_a_repeated_table_get_their_own_alias():
    spec = mbql.check(
        {"metric": "count", "group_by": ["customers2.name"],
         "joins": [{"table": "customers", "left": "customer_id", "right": "id"},
                   {"table": "customers", "left": "customers.id", "right": "id"}]},
        ORDERS_WITH_CUSTOMER, lookup,
    )  # fmt: skip
    assert [j["alias"] for j in spec["joins"]] == ["customers", "customers2"]
    assert spec["joins"][1]["left"] == "customers.id"
    q = mbql.build(spec, 9, 2, ORDERS_WITH_CUSTOMER, lookup)
    assert q["stages"][0]["joins"][1]["conditions"][0][2][1]["join-alias"] == "customers"
    assert mbql.read(q, ORDERS_WITH_CUSTOMER, lookup) == spec


@pytest.mark.parametrize("joins, words", [
    ([{"table": "nope", "left": "customer_id", "right": "id"}], "Unknown table 'nope'"),
    ([{"table": "customers", "left": "customer_id", "right": "phone"}], "Unknown column 'phone' in customers"),
    ([{"table": "customers", "left": "nope", "right": "id"}], "Unknown column 'nope' for the join"),
    ([{"table": "customers", "left": "city", "right": "id"}], "same kind of value"),
    ([{"table": "customers", "left": "customer_id", "right": "id"}] * 4, "at most 3"),
    (["customers"], "Each join must be like"),
])  # fmt: skip
def test_join_mistakes_are_explained(joins, words):
    with pytest.raises(mbql.QueryError, match=words):
        mbql.check({"metric": "count", "joins": joins}, ORDERS_WITH_CUSTOMER, lookup)


def test_no_joins_without_a_lookup_and_repeated_result_names_match_metabase():
    with pytest.raises(mbql.QueryError, match="not possible"):
        mbql.check(BY_CUSTOMER, ORDERS_WITH_CUSTOMER)
    spec = mbql.check(
        {"metric": "count", "group_by": ["city", "customers.city"],
         "joins": [{"table": "customers", "left": "customer_id", "right": "id"}]}, ORDERS_WITH_CUSTOMER, lookup,
    )  # fmt: skip
    assert mbql.result_columns(spec) == (["city", "city_2"], ["count"])  # as Metabase names them


def test_a_join_saved_in_metabases_editor_is_read(svc, mb, alice):
    q = copy.deepcopy(LIVE_QUERY)
    st = q["stages"][0]
    st["joins"] = [{"lib/type": "mbql/join", "lib/options": {"lib/uuid": "j"}, "alias": "Customers - Customer",
                    "strategy": "left-join", "fields": "all", "ident": "x",
                    "conditions": [["=", {"lib/uuid": "c"}, ref(77), ref(90, **{"join-alias": "Customers - Customer"})]],
                    "stages": [{"lib/type": "mbql.stage/mbql", "source-table": 10}]}]  # fmt: skip
    mb.metadata["tables"][0]["fields"] = ORDERS_WITH_CUSTOMER
    mb.cards[50]["dataset_query"] = q
    read = tools.run_tool(svc.context(alice, [4]), "get_query", {"chart_id": 50})
    assert read["query"]["joins"][0]["alias"] == "Customers - Customer"
    assert {"name": "Customers - Customer.name", "kind": "text"} in read["columns"]
    inner = copy.deepcopy(q)
    inner["stages"][0]["joins"][0]["strategy"] = "inner-join"
    mb.cards[50]["dataset_query"] = inner
    assert "advanced" in tools.run_tool(svc.context(alice, [4]), "get_query", {"chart_id": 50})["error"]


def test_adding_a_join_previews_approves_and_undoes(svc, store, mb, alice):
    mb.metadata["tables"][0]["fields"] = ORDERS_WITH_CUSTOMER
    p = svc.propose_query(alice, 4, 50, BY_CUSTOMER, "Revenue per customer", "by customer name")
    draft = mb.cards[p["draft_id"]]
    assert draft["dataset_query"]["stages"][0]["joins"][0]["alias"] == "customers"
    assert draft["visualization_settings"] == {"graph.dimensions": ["name"], "graph.metrics": ["sum"]}
    assert "joining customers" in p["new"] and "using Customers" in public(p)["new"]  # the user reads business words
    svc.approve(alice, p["id"])
    assert mb.cards[50]["dataset_query"]["stages"][0]["joins"]
    svc.undo(alice, p["id"])
    assert mb.cards[50]["dataset_query"] == LIVE_QUERY


def test_only_tables_the_user_may_query_can_be_joined(svc, mb, alice):
    mb.metadata["tables"][0]["fields"] = ORDERS_WITH_CUSTOMER
    hidden = dict(BY_CUSTOMER, joins=[{"table": "payroll", "left": "customer_id", "right": "id"}])
    assert "Unknown table 'payroll'" in expect(400, svc.propose_query, alice, 4, 50, hidden, "x")
    mb.rights[1]["create-queries"] = {"public": "no"}
    from app.ai.tools import tables

    tables._cache.clear()
    assert expect(400, svc.propose_query, alice, 4, 50, BY_CUSTOMER, "x")
    assert set(mb.cards) == BASE


def test_a_new_chart_with_a_join_is_built_without_sql(svc, store, mb, alice):
    mb.metadata["tables"][0]["fields"] = ORDERS_WITH_CUSTOMER
    script = [call("propose_new_chart", title="Revenue per customer", display="bar", table="orders",
                   query=BY_CUSTOMER, explain="Top 10 customers by revenue")]  # fmt: skip
    out, _ = run_agent(svc, store, alice, 4, script, "bar chart of the top 10 customers by revenue", version="v2")
    p = out["proposal"]
    assert p["kind"] == "new_chart" and "joining customers" in p["new"]
    new = [c for cid, c in mb.cards.items() if cid not in BASE]
    assert new and new[0]["dataset_query"]["stages"][0]["joins"][0]["stages"][0]["source-table"] == 10
    assert "native" not in json.dumps(new[0]["dataset_query"])


# ---------------------------------------------------------------- columns written with their table; joins in any order
def test_a_column_may_be_written_with_its_own_table_with_or_without_schema():
    """Reported: "kaggle.customers.customer_city" on a chart of kaggle.customers was refused as unknown."""
    spec = mbql.check({"metric": "count", "group_by": ["orders.city"], "sort": {"by": "orders.city"}}, FIELDS, lookup,
                      "orders")  # fmt: skip
    assert spec["group_by"] == [{"column": "city"}] and spec["sort"]["by"] == "city"
    spec = mbql.check({"metric": "count", "group_by": ["kaggle.sellers.city"]}, CUSTOMERS, lookup, "kaggle.sellers")
    assert spec["group_by"] == [{"column": "city"}]
    with pytest.raises(mbql.QueryError, match="Unknown column 'payments.city'"):
        mbql.check({"metric": "count", "group_by": ["payments.city"]}, FIELDS, lookup, "orders")


def test_a_joined_column_may_be_written_with_the_tables_full_name():
    spec = mbql.check(
        {"metric": "count", "group_by": ["kaggle.sellers.name"],
         "joins": [{"table": "kaggle.sellers", "left": "kaggle.orders.customer_id", "right": "id"}]},
        ORDERS_WITH_CUSTOMER, lookup, "kaggle.orders",
    )  # fmt: skip
    assert spec["group_by"] == [{"column": "sellers.name"}] and spec["joins"][0]["left"] == "customer_id"


def test_joins_may_be_listed_before_the_join_they_build_on():
    """Reported: a join on kaggle.orders' column was listed before the kaggle.orders join and refused."""
    spec = mbql.check(
        {"metric": "count", "group_by": ["sellers.name"],
         "joins": [{"table": "kaggle.sellers", "left": "customers.id", "right": "id"},
                   {"table": "customers", "left": "customer_id", "right": "id"}]},
        ORDERS_WITH_CUSTOMER, lookup,
    )  # fmt: skip
    assert [j["alias"] for j in spec["joins"]] == ["customers", "sellers"]  # each after the one it uses
    q = mbql.build(spec, 9, 2, ORDERS_WITH_CUSTOMER, lookup)
    assert mbql.read(q, ORDERS_WITH_CUSTOMER, lookup) == spec
    with pytest.raises(mbql.QueryError, match="Unknown column 'nobody.id'"):
        mbql.check({"metric": "count", "joins": [{"table": "customers", "left": "nobody.id", "right": "id"}]},
                   ORDERS_WITH_CUSTOMER, lookup)  # fmt: skip


# ---------------------------------------------------------------- BUG-20: "only show 2017" on a chart
def test_only_2017_is_that_year_never_this_year(svc, store, mb, alice):
    """Reported (QA T40, T155): "only show 2017" became "created_at is in this year"."""
    from app.ai.agent import Turn
    from tests.helpers import run_agent

    this_year = {"metric": "sum", "column": "amount", "group_by": ["city"],
                 "filters": [{"column": "created_at", "op": "this", "unit": "year"}]}  # fmt: skip
    in_2017 = dict(this_year, filters=[{"column": "created_at", "op": "=", "values": ["2017"]}])
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": this_year}}]),
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": in_2017}}]),
        Turn(text="ok"),
    ], "in Avg by city only show 2017")  # fmt: skip
    err = model.results[0][0]["response"]["error"]
    assert "asked for 2017" in err and "uses this year" in err and '"between"' in err
    assert res["proposal"]["new"] == "Sum of amount by city, where created_at is in 2017"
    draft = mbql.read(mb.cards[res["proposal"]["draft_id"]]["dataset_query"], FIELDS)
    assert draft["filters"] == [{"column": "created_at", "op": "between", "values": ["2017-01-01", "2017-12-31"]}]


# ---------------------------------------------------------------- joins must follow a real link (live test, BUG-50)
def test_a_join_of_two_unrelated_ids_is_refused_and_real_links_pass():
    """Found in the live re-test: "revenue by product category" joined orders.id = products.id (an order number to a
    product number). Metabase knows which id columns belong together; others are refused."""
    orders = [{"id": 1, "name": "id", "base_type": "type/Integer", "semantic_type": "type/PK"},
              {"id": 2, "name": "amount", "base_type": "type/Decimal"},
              {"id": 3, "name": "customer_id", "base_type": "type/Integer", "fk_target_field_id": 9}]  # fmt: skip
    tables = {
        "products": {"table_id": 5, "name": "products", "fields": [
            {"id": 10, "name": "id", "base_type": "type/Integer", "semantic_type": "type/PK"},
            {"id": 11, "name": "category", "base_type": "type/Text"}]},
        "order_items": {"table_id": 6, "name": "order_items", "fields": [
            {"id": 20, "name": "order_id", "base_type": "type/Integer", "fk_target_field_id": 1},
            {"id": 21, "name": "product_id", "base_type": "type/Integer", "fk_target_field_id": 10}]},
        "payments": {"table_id": 7, "name": "payments", "fields": [
            {"id": 30, "name": "order_id", "base_type": "type/Integer", "fk_target_field_id": 1}]},
        "notes": {"table_id": 8, "name": "notes", "fields": [{"id": 40, "name": "ref", "base_type": "type/Integer"}]},
    }  # fmt: skip

    def spec(table, left, right, group):
        return {"metric": "sum", "column": "amount", "group_by": [group],
                "joins": [{"table": table, "left": left, "right": right}]}  # fmt: skip

    with pytest.raises(mbql.QueryError, match="do not belong together.*product_id"):
        mbql.check(spec("products", "id", "id", "products.category"), orders, tables.get, "orders")
    # one points to the other (either way round), or both point to the same key: fine
    mbql.check(
        dict(spec("order_items", "id", "order_id", "order_items.product_id"), metric="distinct", column="id"),
        orders,
        tables.get,
        "orders",
    )  # fmt: skip  (a sum of orders.amount here would repeat it: refused)
    items = tables["order_items"]["fields"]
    mbql.check(
        {
            "metric": "count",
            "group_by": ["products.category"],
            "joins": [{"table": "products", "left": "product_id", "right": "id"}],
        },
        items,
        tables.get,
        "order_items",
    )
    mbql.check({"metric": "count", "joins": [{"table": "payments", "left": "order_id", "right": "order_id"}]},
               items, tables.get, "order_items")  # fmt: skip
    # Metabase knows no keys on one side (text codes, plain numbers): left to the model
    mbql.check(spec("notes", "id", "ref", "notes.ref"), orders, tables.get, "orders")


# ---------------------------------------------------------------- BUG-42: several measures in one chart
ORDERS_PK = [{"id": 1, "name": "id", "base_type": "type/Integer", "semantic_type": "type/PK"},
             {"id": 2, "name": "amount", "base_type": "type/Decimal"},
             {"id": 3, "name": "created_at", "base_type": "type/Date"},
             {"id": 4, "name": "city", "base_type": "type/Text"}]  # fmt: skip
PAYMENTS = {"table_id": 7, "name": "payments", "fields": [
    {"id": 30, "name": "order_id", "base_type": "type/Integer", "fk_target_field_id": 1},
    {"id": 31, "name": "value", "base_type": "type/Decimal"}]}  # fmt: skip


def _pay(key):
    return PAYMENTS if key in ("payments", 7) else None


def test_two_measures_are_built_read_back_and_described():
    spec = mbql.check({"metric": "count", "group_by": [{"column": "created_at", "unit": "month"}],
                       "more": [{"metric": "sum", "column": "amount", "as": "line"}]}, ORDERS_PK)  # fmt: skip
    assert mbql.describe(spec) == "Count of rows and Sum of amount (as line) by created_at (month)"
    assert mbql.result_columns(spec) == (["created_at"], ["count", "sum"]) and mbql.series_shapes(spec) == {
        "sum": "line"
    }
    q = mbql.build(spec, 9, 2, ORDERS_PK)
    assert [a[0] for a in q["stages"][0]["aggregation"]] == ["count", "sum"]
    back = mbql.read(q, ORDERS_PK)
    assert (
        back["more"] == [{"metric": "sum", "column": "amount"}] and back["metric"] == "count"
    )  # "as" lives in the chart's settings
    # two sums are named as Metabase names them
    two = mbql.check({"metric": "sum", "column": "amount", "group_by": ["city"],
                      "more": [{"metric": "sum", "column": "id"}]}, ORDERS_PK)  # fmt: skip
    assert mbql.result_columns(two)[1] == ["sum", "sum_2"]


@pytest.mark.parametrize("spec, match", [
    ({"metric": "rows", "more": [{"metric": "count"}]}, "cannot be used with metric \"rows\""),
    ({"metric": "count", "more": [{"metric": "count"}]}, "listed twice"),
    ({"metric": "count", "more": [{"metric": "sum", "column": "city"}]}, "not a number column"),
    ({"metric": "count", "more": [{"metric": "avg", "column": "amount"}, {"metric": "max", "column": "amount"},
                                  {"metric": "min", "column": "amount"}]}, "At most 3 measures"),
    ({"metric": "count", "more": [{"metric": "sum", "column": "amount", "as": "pie"}]}, "'as' must be one of"),
])  # fmt: skip
def test_bad_extra_measures_are_refused_with_the_reason(spec, match):
    with pytest.raises(mbql.QueryError, match=match):
        mbql.check(spec, ORDERS_PK)


def test_a_join_that_repeats_the_charts_rows_never_counts_or_sums_them():
    """QA (BUG-42 runs): "orders" joined to payments counted payment rows, more than the real orders."""
    join = [{"table": "payments", "left": "id", "right": "order_id"}]
    with pytest.raises(mbql.QueryError, match='several rows for each id.*"metric": "distinct", "column": "id"'):
        mbql.check({"metric": "count", "group_by": ["city"], "joins": join}, ORDERS_PK, _pay, "orders")
    with pytest.raises(mbql.QueryError, match="sum of amount would take each value once per payments row"):
        mbql.check({"metric": "distinct", "column": "id", "more": [{"metric": "sum", "column": "amount"}],
                    "joins": join}, ORDERS_PK, _pay, "orders")  # fmt: skip
    ok = mbql.check({"metric": "distinct", "column": "id", "group_by": ["city"], "joins": join,
                     "more": [{"metric": "sum", "column": "payments.value"}]}, ORDERS_PK, _pay, "orders")  # fmt: skip
    assert len(mbql.measures(ok)) == 2
    # the other way round (many payments -> one order) repeats nothing
    orders = {"table_id": 9, "name": "orders", "fields": ORDERS_PK}
    mbql.check({"metric": "count", "group_by": ["orders.city"], "joins": [{"table": "orders", "left": "order_id",
                "right": "id"}]}, PAYMENTS["fields"], lambda k: orders if k in ("orders", 9) else None, "payments")  # fmt: skip


def test_distinct_of_an_amount_is_never_a_count_of_things():
    """BUG-42 live re-test: "order count" became "Number of different order_items.price"."""
    items = {"table_id": 8, "name": "order_items", "fields": [
        {"id": 40, "name": "order_id", "base_type": "type/Integer", "fk_target_field_id": 1},
        {"id": 41, "name": "price", "base_type": "type/Decimal"}]}  # fmt: skip
    lk = lambda k: items if k in ("order_items", 8) else None  # noqa: E731
    join = [{"table": "order_items", "left": "id", "right": "order_id"}]
    with pytest.raises(mbql.QueryError, match=r"amount.*distinct.*on their id column \(id, order_items.order_id"):
        mbql.check({"metric": "distinct", "column": "order_items.price", "joins": join,
                    "more": [{"metric": "sum", "column": "order_items.price"}]}, ORDERS_PK, lk, "orders")  # fmt: skip
    with pytest.raises(mbql.QueryError, match="amount"):
        mbql.check({"metric": "count", "more": [{"metric": "distinct", "column": "amount"}]}, ORDERS_PK)
    ok = mbql.check({"metric": "distinct", "column": "id", "joins": join,
                     "more": [{"metric": "sum", "column": "order_items.price"}]}, ORDERS_PK, lk, "orders")  # fmt: skip
    assert mbql.describe(ok).startswith("Number of different id and Sum of order_items.price")


# ---------------------------------------------------------------- calculated measures (formula)
NUM = [{"id": 1, "name": "quantity", "base_type": "type/Integer"},
       {"id": 2, "name": "unit_price", "base_type": "type/Decimal"},
       {"id": 3, "name": "city", "base_type": "type/Text"},
       {"id": 4, "name": "discount", "base_type": "type/Decimal"}]  # fmt: skip


@pytest.mark.parametrize("given, kept", [
    ("quantity * unit_price", "quantity * unit_price"),
    ("quantity × unit_price", "quantity * unit_price"),
    ("[quantity] * [unit_price]", "quantity * unit_price"),  # Metabase's own way of writing it
    ("(unit_price - discount) * quantity", "(unit_price - discount) * quantity"),
    ("unit_price / (quantity * 2)", "unit_price / (quantity * 2)"),
])  # fmt: skip
def test_a_formula_is_checked_built_and_read_back(given, kept):
    spec = mbql.check({"metric": "sum", "formula": given, "label": "Revenue", "group_by": ["city"]}, NUM)
    assert spec["formula"] == kept and spec["label"] == "Revenue"
    q = mbql.build(spec, 10, 1, NUM)
    agg = q["stages"][0]["aggregation"][0]
    assert agg[0] == "sum" and agg[1]["display-name"] == "Revenue" and agg[2][0] in "+-*/"
    back = mbql.read(q, NUM)
    assert back["formula"] == kept and back["label"] == "Revenue"
    assert "Sum of" in mbql.describe(spec) and 'named "Revenue"' in mbql.describe(spec)


@pytest.mark.parametrize("bad, words", [
    ({"metric": "sum", "formula": "quantity * city"}, "not a number column"),
    ({"metric": "count", "formula": "quantity * unit_price"}, "can be used with"),
    ({"metric": "sum", "formula": "quantity"}, "single column"),
    ({"metric": "sum", "formula": "quantity * (unit_price"}, "not closed"),
    ({"metric": "sum", "formula": "quantity; drop"}, "can only use"),
    ({"metric": "sum", "column": "city", "formula": "quantity * unit_price"}, "not both"),
])  # fmt: skip
def test_formula_mistakes_are_explained(bad, words):
    with pytest.raises(mbql.QueryError, match=words):
        mbql.check(dict(bad, group_by=["city"]), NUM)


def test_a_second_measure_can_be_a_formula_too():
    spec = mbql.check(
        {"metric": "count", "group_by": ["city"], "more": [{"metric": "sum", "formula": "quantity * unit_price"}]}, NUM
    )
    assert spec["more"][0]["formula"] == "quantity * unit_price"
    assert mbql.read(mbql.build(spec, 10, 1, NUM), NUM)["more"][0]["formula"] == "quantity * unit_price"


def test_a_part_of_a_calculation_the_user_named_is_never_dropped():
    from app.ai.tools.build import dropped_part

    cols = [("price", {"name": "price", "base_type": "type/Decimal"}),
            ("freight_value", {"name": "freight_value", "base_type": "type/Decimal"}),
            ("order_item_id", {"name": "order_item_id", "base_type": "type/Integer"}),
            ("quantity", {"name": "quantity", "base_type": "type/Integer"}),
            ("unit_price", {"name": "unit_price", "base_type": "type/Decimal"})]  # fmt: skip

    def spec(**k):
        return {"metric": "sum", "column": None, "group_by": [{"column": "cat"}], "filters": [], **k}

    said = "total order value (item price plus freight) by category"  # live: became a sum of price alone
    assert "freight_value" in dropped_part(said, spec(column="price"), cols)
    assert dropped_part(said, spec(formula="price + freight_value"), cols) is None
    said = "revenue: quantity times unit price by category"
    assert "quantity" in dropped_part(said, spec(column="unit_price"), cols)
    assert dropped_part(said, spec(formula="quantity * unit_price"), cols) is None
    assert dropped_part("orders with price above 100 by category", spec(column="price"), cols) is None


def test_a_formula_uses_only_parts_the_user_named():
    """Live: "quantity times unit price" on a table with no quantity became "price × freight_value"."""
    from app.ai.tools.build import unasked_formula

    def spec(f):
        return {"metric": "sum", "column": None, "formula": f, "group_by": []}

    said = "sales value (quantity times unit price) by category"
    assert "freight_value" in unasked_formula(said, spec("price * freight_value"))
    assert unasked_formula(said, spec("quantity * unit_price")) is None
    assert unasked_formula("add a chart of revenue by product category", spec("quantity * unit_price")) is None
    assert unasked_formula("item price plus freight by category", spec("price + freight_value")) is None


def test_a_part_of_a_calculation_no_column_holds_is_said_not_skipped():
    """Live: "quantity times unit price" on items with no quantity became a plain sum of price, without a word."""
    from app.ai.tools.build import dropped_part

    cols = [("price", {"name": "price", "base_type": "type/Decimal"}),
            ("freight_value", {"name": "freight_value", "base_type": "type/Decimal"})]  # fmt: skip
    spec = {"metric": "sum", "column": "price", "group_by": [], "filters": []}
    assert '"quantity"' in dropped_part("sales value (quantity times unit price) by category", spec, cols)
    plus = dict(spec, column=None, formula="price + freight_value")
    assert dropped_part("item price plus freight by category", plus, cols) is None


# ---------------------------------------------------------------- a copy with other data (BUG-74)
Y2017 = dict(
    mbql.read(LIVE_QUERY, FIELDS), filters=[{"column": "created_at", "op": "=", "unit": "year", "values": ["2017"]}]
)


def test_a_copy_of_a_query_builder_chart_gets_its_own_query_and_the_original_stays(svc, mb, alice):
    # live: "copy Total Revenue per Month and make the copy show only 2017" could not be built at all
    p = svc.propose_duplicate_chart(alice, 4, 50, "Avg by city (2017)", new_query=Y2017)
    assert p["kind"] == "duplicate_chart" and "2017" in p["new"]
    new = next(c for cid, c in mb.cards.items() if cid not in BASE and c.get("name") == "Avg by city (2017)")
    assert new["dataset_query"]["stages"][0].get("filters") and mb.cards[50]["dataset_query"] == LIVE_QUERY
    svc.reject(alice, p["id"])


def test_a_copy_that_would_be_empty_says_so(svc, mb, alice):
    mb.rows = 0  # live: that chart's data is 2025-2026, so "only 2017" shows nothing
    p = svc.propose_duplicate_chart(alice, 4, 50, "Avg by city (2017)", new_query=Y2017)
    assert any("no rows" in w for w in p["warnings"])


def test_a_copy_query_is_checked_and_points_back_to_the_charts_own_query(svc, mb, alice):
    err = expect(400, svc.propose_duplicate_chart, alice, 4, 50, "x", new_query={"metric": "sum"})
    assert "column" in err and "start from it" in err
    assert "same query" in expect(
        400, svc.propose_duplicate_chart, alice, 4, 50, "x", new_query=mbql.read(LIVE_QUERY, FIELDS)
    )
    assert "new_sql" in expect(400, svc.propose_duplicate_chart, alice, 4, 51, "x", new_query=TOP2)  # a SQL chart
    assert set(mb.cards) == BASE


def test_weekday_words_become_a_weekday_grouping_never_a_day():
    # live: "which weekday gets the most orders?" was refused ("day-of-week" unknown) and became orders per DAY
    for word in ("weekday", "day-of-week", "day of week", "day_of_week"):
        spec = mbql.check({"metric": "count", "group_by": [{"column": "created_at", "unit": word}]}, FIELDS)
        assert spec["group_by"] == [{"column": "created_at", "unit": "day-of-week"}]
        assert mbql.describe(spec) == "Count of rows by created_at (weekday)"
    with pytest.raises(mbql.QueryError):  # a filter period stays a real period
        mbql.check({"metric": "count", "filters": [{"column": "created_at", "op": "last", "values": [2],
                                                    "unit": "day-of-week"}]}, FIELDS)  # fmt: skip
