"""Tests for editing the SQL of SQL charts. Run: python tests/test_sql.py"""

import copy
import json
import os
import sys
import tempfile

os.environ.setdefault("METABASE_SECRET", "test-secret-test-secret-test-secret-32")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_agent import FakeModel, call  # noqa: E402

from app.ai import tools  # noqa: E402
from app.ai.agent import Agent, Turn  # noqa: E402
from app.core import security  # noqa: E402
from app.db.store import Store  # noqa: E402
from app.integrations import metabase as m  # noqa: E402
from app.services.service import Service, ServiceError, public  # noqa: E402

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


def classic(sql):
    return {"type": "native", "database": 2, "native": {"query": sql, "template-tags": copy.deepcopy(TAG)}}


def newshape(sql):
    return {
        "database": 2,
        "lib/type": "mbql/query",
        "stages": [{"lib/type": "mbql.stage/native", "native": sql, "template-tags": [dict(TAG["city"])]}],
    }


cards = {
    41: {
        "id": 41,
        "name": "Trend",
        "display": "bar",
        "description": None,
        "dataset_query": classic(SQL41),
        "visualization_settings": {"graph.dimensions": ["month"], "graph.metrics": ["revenue"]},
        "result_metadata": [{"name": "month"}, {"name": "revenue"}],
    },
    42: {
        "id": 42,
        "name": "By payment",
        "display": "pie",
        "description": None,
        "dataset_query": classic(SQL42),
        "visualization_settings": {},
        "result_metadata": [{"name": "payment_mode"}, {"name": "orders_count"}, {"name": "revenue"}],
    },
    43: {
        "id": 43,
        "name": "Count (new shape)",
        "display": "scalar",
        "description": None,
        "dataset_query": newshape(SQL_NEW_SHAPE),
        "visualization_settings": {},
        "result_metadata": [{"name": "n"}],
    },
    44: {
        "id": 44,
        "name": "Query builder chart",
        "display": "bar",
        "description": None,
        "dataset_query": {"type": "query", "database": 2, "query": {"source-table": 5}},
        "visualization_settings": {},
    },
    60: {
        "id": 60,
        "name": "Not yours",
        "display": "bar",
        "description": None,
        "dataset_query": classic(SQL41),
        "visualization_settings": {},
    },
}


def dc(i, cid):
    return {
        "id": i,
        "card_id": cid,
        "row": i,
        "col": 0,
        "size_x": 12,
        "size_y": 4,
        "parameter_mappings": [],
        "series": [],
        "visualization_settings": {},
        "dashboard_tab_id": None,
    }


dashboards = {
    4: {"id": 4, "name": "Sales", "parameters": [], "dc": [dc(1, 41), dc(2, 42), dc(3, 43), dc(4, 44)]},
    6: {"id": 6, "name": "Other", "parameters": [], "dc": [dc(9, 60)]},
}
nxt = {"id": 700, "dc": 5000}
METADATA = {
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
        {"name": "secret_table", "fields": [{"name": "password", "base_type": "type/Text"}]},
    ]
}
runs = []


def columns_of(sql):
    """Pretend database: the column names are the AS aliases (or the bare names) of the SELECT list."""
    if "BADCOL" in sql:
        return None
    head = sql.split(" FROM ")[0].replace("SELECT", "")
    out = []
    for part in head.split(","):
        part = part.strip()
        out.append(part.split(" AS ")[-1].strip() if " AS " in part else part.split(".")[-1])
    return out


def render(d):
    out = copy.deepcopy(d)
    out["dashcards"] = [dict(x, card=dict(cards[x["card_id"]])) for x in out.pop("dc")]
    return out


def fake(method, path, **kw):
    p = path.strip("/").split("/")
    j = kw.get("json") or {}
    if p[1] == "database":
        return METADATA if len(p) > 3 else {"id": 2, "engine": "postgres"}
    if p[1] == "card":
        cid = int(p[2])
        if len(p) > 3 and p[3] == "query":
            runs.append(cid)
            sql = tools.native_sql(cards[cid]) or ""
            cols = columns_of(sql)
            if cols is None:
                return {"status": "failed", "error": 'column "badcol" does not exist'}
            return {"data": {"cols": [{"name": c} for c in cols], "rows": [[1] * len(cols)] * 3}}
        if method == "GET":
            return copy.deepcopy(cards[cid])
        if method == "PUT":
            cards[cid].update(
                {k: copy.deepcopy(v) for k, v in j.items() if k not in ("enable_embedding", "embedding_params")}
            )
            return {}
        if method == "POST":
            c = copy.deepcopy(cards[cid])
            c["id"] = nxt["id"]
            nxt["id"] += 1
            cards[c["id"]] = c
            return c
        if method == "DELETE":
            del cards[cid]
            return {}
    did = int(p[2])
    if method == "GET":
        return render(dashboards[did])
    if method == "PUT":
        if "dashcards" in j:
            old = {x["id"]: x for x in dashboards[did]["dc"]}
            new = []
            for x in j["dashcards"]:
                if x["id"] < 0:
                    x = dict(x, id=nxt["dc"])
                    nxt["dc"] += 1
                new.append(dict(old.get(x["id"], {}), **x))
            dashboards[did]["dc"] = new
        return {}
    if method == "POST":
        if dashboards[did].get("has_dq") and not j.get("is_deep_copy"):
            raise m.MetabaseError(
                "POST /api/dashboard/%d/copy -> HTTP 400: You cannot do a shallow copy of this dashboard "
                "because it contains Dashboard Questions." % did
            )
        d = copy.deepcopy(dashboards[did])
        d["id"] = nxt["id"]
        nxt["id"] += 1
        d["name"] = j["name"]
        for x in d["dc"]:
            x["id"] = nxt["dc"]
            nxt["dc"] += 1
            if j.get("is_deep_copy"):
                c = copy.deepcopy(cards[x["card_id"]])
                c["id"] = nxt["id"]
                nxt["id"] += 1
                cards[c["id"]] = c
                x["card_id"] = c["id"]
        dashboards[d["id"]] = d
        return d
    if method == "DELETE":
        del dashboards[did]
        return {}


m.mb = fake


def expect(status, fn, *a, **k):
    try:
        fn(*a, **k)
    except ServiceError as e:
        assert e.status == status, f"expected {status}, got {e.status}: {e.message}"
        return e.message
    raise AssertionError(f"expected ServiceError {status}")


def main():
    store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
    svc = Service(store)
    alice = store.create_user("alice", security.hash_password("pw"))
    bob = store.create_user("bob", security.hash_password("pw"))
    store.add_dashboard(alice, 4, "Sales")
    store.add_dashboard(bob, 6, "Other")
    base = set(cards)

    # ---- 1. preview: the live chart is untouched, a draft copy holds the new SQL and was test-run
    new = SQL42.replace("ORDER BY 3 DESC;", "ORDER BY 3 DESC LIMIT 5;")
    p = svc.propose_sql(alice, 4, 42, new, "Show only the top 5 payment modes", "show top 5")
    assert p["kind"] == "sql" and p["status"] == "pending" and p["draft_id"] in cards
    assert tools.native_sql(cards[42]) == SQL42 and tools.native_sql(cards[p["draft_id"]]) == new
    assert p["draft_id"] in runs and p["warnings"] == []
    pub = public(p)
    assert pub["explain"] and "top 5" in pub["summary"] and pub["new"] == new and pub["old"] == SQL42
    assert svc.embed_token(alice, "question", p["draft_id"])
    expect(403, svc.embed_token, bob, "question", p["draft_id"])
    print("1 preview: live SQL untouched; draft chart has the new SQL and was test-run; embed allowed for owner only")

    # ---- 2. approve: backup file, live chart changed, draft gone
    out = svc.approve(alice, p["id"])
    assert out["status"] == "applied" and tools.native_sql(cards[42]) == new
    assert cards[42]["dataset_query"]["native"]["template-tags"] == TAG  # variables survive
    assert set(cards) == base  # draft deleted
    (b,) = store.backups_for(p["id"])
    assert b["name"] == "sql_42" and b["state"]["dataset_query"]["native"]["query"] == SQL42
    print("2 approve: backup saved, live chart has the new SQL, variables kept, draft deleted")

    # ---- 3. undo restores; undo refused when someone changed it again
    svc.undo(alice, p["id"])
    assert tools.native_sql(cards[42]) == SQL42
    p2 = svc.propose_sql(alice, 4, 42, new, "top 5")
    svc.approve(alice, p2["id"])
    cards[42]["dataset_query"]["native"]["query"] = "SELECT 1 FROM orders WHERE 1=1 [[AND city = {{city}}]]"
    expect(409, svc.undo, alice, p2["id"])
    cards[42]["dataset_query"]["native"]["query"] = SQL42
    print("3 undo: restores the old SQL; refuses if the chart was changed again")

    # ---- 4. stale: SQL changed by someone else between preview and approve
    p3 = svc.propose_sql(alice, 4, 42, new, "top 5")
    cards[42]["dataset_query"]["native"]["query"] = SQL42 + " "
    expect(409, svc.approve, alice, p3["id"])
    assert set(cards) == base
    cards[42]["dataset_query"]["native"]["query"] = SQL42
    print("4 stale: approve refused if the SQL changed meanwhile")

    # ---- 5. reject cleans the draft
    p4 = svc.propose_sql(alice, 4, 42, new, "top 5")
    svc.reject(alice, p4["id"])
    assert set(cards) == base and tools.native_sql(cards[42]) == SQL42
    print("5 reject: draft deleted, live chart unchanged")

    # ---- 6. safety rules refuse bad SQL before anything is created
    bad = {
        "drop": "DROP TABLE orders",
        "two statements": "SELECT 1 FROM orders WHERE city={{city}}; DELETE FROM orders",
        "other table": "SELECT password FROM secret_table WHERE city={{city}}",
        "variable removed": "SELECT payment_mode FROM orders",
        "new variable": SQL42.replace("GROUP BY", "AND x = {{x}} GROUP BY"),
        "sleep": "SELECT pg_sleep(30) FROM orders WHERE city={{city}}",
        "empty": "   ",
    }
    for name, sql in bad.items():
        expect(400, svc.propose_sql, alice, 4, 42, sql, "x")
        assert set(cards) == base, name
    expect(403, svc.propose_sql, alice, 6, 60, new, "x")  # a dashboard that is not Alice's
    expect(400, svc.propose_sql, alice, 4, 60, new, "x")  # a chart that is not on her dashboard
    print(
        "6 safety: DROP / 2 statements / other table / lost variable / new variable / pg_sleep / empty / "
        "other user -> all refused, nothing created"
    )

    # ---- 7. database rejects the query: friendly 400 and the draft is removed
    msg = expect(400, svc.propose_sql, alice, 4, 42, SQL42.replace("payment_mode,", "BADCOL,"), "x")
    assert "does not run" in msg and "badcol" in msg and set(cards) == base
    print("7 bad column: preview refused with the database message, draft removed")

    # ---- 8. warnings: columns change, chart settings point at a column that is gone
    p5 = svc.propose_sql(
        alice, 4, 41, SQL41.replace("SUM(amount) AS revenue", "SUM(amount) AS total"), "rename revenue"
    )
    assert any("columns changed" in w for w in p5["warnings"]) and any(
        "revenue" in w and "settings" in w for w in p5["warnings"]
    )
    svc.reject(alice, p5["id"])
    print("8 warnings: changed columns and broken chart settings are reported")

    # ---- 9. query-builder chart is refused politely; the newer stages shape works too
    msg = expect(400, svc.propose_sql, alice, 4, 44, "SELECT 1", "x")
    assert "query builder" in msg
    p6 = svc.propose_sql(alice, 4, 43, SQL_NEW_SHAPE.replace("COUNT(*)", "COUNT(DISTINCT id)"), "distinct")
    svc.approve(alice, p6["id"])
    assert "COUNT(DISTINCT id)" in cards[43]["dataset_query"]["stages"][0]["native"]
    assert cards[43]["dataset_query"]["stages"][0]["template-tags"] == [dict(TAG["city"])]
    svc.undo(alice, p6["id"])
    assert tools.native_sql(cards[43]) == SQL_NEW_SHAPE
    print("9 query-builder chart refused politely; the newer 'stages' query shape also works (apply + undo)")

    # ---- 10. Gemini side: read tools + propose, with a retry after a refused query
    ctx = svc.context(alice, [4])
    assert tools.run_tool(ctx, "get_sql", {"chart_id": 42})["variables"] == ["city"]
    assert "query builder" in tools.run_tool(ctx, "get_sql", {"chart_id": 44})["error"]
    schema = tools.run_tool(ctx, "get_schema", {"dashboard_id": 4})
    assert [t["table"] for t in schema["tables"]] == ["orders"]  # secret_table is not on the dashboard
    assert {"name": "amount", "type": "Float"} in schema["tables"][0]["columns"]
    assert tools.run_tool(ctx, "get_schema", {"dashboard_id": 6})["error"]
    assert "rows" not in json.dumps(schema)
    model = FakeModel(
        [
            call("get_sql", chart_id=42),
            call("get_schema", dashboard_id=4),
            call("propose_sql", chart_id=42, new_sql="DROP TABLE orders", explain="oops"),
            call("propose_sql", chart_id=42, new_sql=new, explain="Top 5 payment modes"),
        ]
    )
    out = Agent(model).handle(svc, alice, 4, "show only top 5 payment modes")
    assert out["proposal"]["kind"] == "sql" and "Top 5" in out["reply"]
    assert "Only a SELECT" in model.results[2][0]["response"]["error"]  # Gemini was told why, then fixed it
    svc.reject(alice, out["proposal"]["id"])
    assert set(cards) == base
    print("10 Gemini: reads SQL + columns (no data rows), was refused once for a bad query, then proposed a valid one")

    # ---- 11. a NEW chart: copy of a SQL chart with new SQL + title, added to the dashboard, wired to the same filter
    dashboards[4]["dc"][1]["parameter_mappings"] = [
        {"parameter_id": "p1", "card_id": 42, "target": ["variable", ["template-tag", "city"]]}
    ]
    count_sql = "SELECT payment_mode, COUNT(*) AS orders_count FROM orders WHERE 1=1 [[AND city = {{city}}]] GROUP BY 1"
    live_dc = copy.deepcopy(dashboards[4]["dc"])
    model = FakeModel(
        [
            call(
                "propose_duplicate_chart",
                chart_id=42,
                new_title="Count of payment modes",
                new_display="bar",
                new_sql=count_sql,
                explain="Orders per payment mode",
            )
        ]
    )
    out = Agent(model).handle(svc, alice, 4, "add a new chart with count of payment modes")
    q = out["proposal"]
    assert q["kind"] == "duplicate_chart" and q["new_sql"] == count_sql and dashboards[4]["dc"] == live_dc
    new_card = store.get_proposal(q["id"])["new_card_id"]
    assert tools.native_sql(cards[new_card]) == count_sql and cards[new_card]["name"] == "Count of payment modes"
    assert cards[new_card]["visualization_settings"] == {} and tools.native_sql(cards[42]) == SQL42
    draft_dc = next(x for x in dashboards[q["draft_id"]]["dc"] if x["card_id"] == new_card)
    assert (
        draft_dc["parameter_mappings"][0]["card_id"] == new_card
        and draft_dc["parameter_mappings"][0]["parameter_id"] == "p1"
    )
    svc.approve(alice, q["id"])
    assert new_card in [x["card_id"] for x in dashboards[4]["dc"]]
    svc.undo(alice, q["id"])
    assert new_card not in cards and [x["card_id"] for x in dashboards[4]["dc"]] == [x["card_id"] for x in live_dc]
    for bad_sql in ("DROP TABLE orders", "SELECT password FROM secret_table WHERE city={{city}}"):
        expect(400, svc.propose_duplicate_chart, alice, 4, 42, "x", None, "", bad_sql, "x")
    expect(400, svc.propose_duplicate_chart, alice, 4, 44, "x", None, "", "SELECT 1", "x")  # query-builder source
    assert set(cards) == base
    # a "new chart" with no idea what it should show is refused so Gemini asks the user instead of guessing
    expect(400, svc.propose_duplicate_chart, alice, 4, 42, "Payment Mode Distribution", "pie", "", None, None, True)
    assert set(cards) == base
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
    assert "Do NOT guess" in model.results[0][0]["response"]["error"] and set(cards) == base
    # a plain copy still works without questions
    cp = svc.propose_duplicate_chart(alice, 4, 42, "Copy of payments", None, "")
    svc.reject(alice, cp["id"])
    assert set(cards) == base
    print("11b new chart without details: refused, Gemini is sent back to ask the user; a plain copy still works")
    print(
        "11 new chart: copy + new SQL added to the dashboard with the same filter wiring; approve/undo work; bad SQL refused"
    )

    # ---- 12. dashboard containing Dashboard Questions: Metabase refuses a shallow draft copy,
    #          so a deep one is used and cleaned up
    dashboards[7] = {
        "id": 7,
        "name": "With dashboard questions",
        "parameters": [],
        "has_dq": True,
        "dc": [dc(20, 41), dc(21, 42)],
    }
    dashboards[7]["dc"][1]["parameter_mappings"] = [
        {"parameter_id": "p1", "card_id": 42, "target": ["variable", ["template-tag", "city"]]}
    ]
    store.add_dashboard(alice, 7, "With DQ")
    base2 = set(cards)
    q = svc.propose_duplicate_chart(alice, 7, 42, "Count of payment modes", "bar", "", count_sql, "orders per mode")
    assert store.get_proposal(q["id"])["draft_deep"] and q["draft_id"] in dashboards
    new_card = store.get_proposal(q["id"])["new_card_id"]
    assert new_card in [x["card_id"] for x in dashboards[q["draft_id"]]["dc"]]
    svc.reject(alice, q["id"])
    assert set(cards) == base2 and q["draft_id"] not in dashboards  # draft dashboard AND its chart copies are gone
    lay = svc.propose_layout(alice, 7, 42, "move_to_top", "move up")
    assert store.get_proposal(lay["id"])["draft_deep"] and lay["draft_id"] in dashboards
    svc.reject(alice, lay["id"])
    assert set(cards) == base2
    q = svc.propose_duplicate_chart(alice, 7, 42, "Count of payment modes", "bar", "", count_sql, "orders per mode")
    new_card = store.get_proposal(q["id"])["new_card_id"]
    draft_id = q["draft_id"]
    svc.approve(alice, q["id"])
    assert set(cards) == base2 | {new_card} and draft_id not in dashboards  # only the new chart is kept
    assert new_card in [x["card_id"] for x in dashboards[7]["dc"]]
    svc.undo(alice, q["id"])
    assert set(cards) == base2
    print(
        "12 dashboard with Dashboard Questions: deep draft copy used, new chart / layout previews work, all drafts cleaned up"
    )

    print("\nALL SQL TESTS PASSED")


main()
