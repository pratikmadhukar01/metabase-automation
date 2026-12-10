"""Gemini tools: read a chart's SQL and the tables it may use, propose new SQL."""

import uuid

from app.ai.tools.context import Context
from app.core.types import ToolResult
from app.integrations import metabase as m
from app.integrations.shapes import database_of, native_sql
from app.safety import sqlcheck

QB_MESSAGE = "This chart is built with the query builder, not SQL: use get_query and propose_query to change its data."
QB_NEW_CHART = (
    "This chart is built with the query builder, so a new chart with its own SQL cannot be based on it. "
    "Pick a SQL chart instead, or change this chart's data with propose_query."
)


def engine_of(database_id: int | None) -> str:
    if database_id is None:
        return "postgres"
    try:
        return m.get_database(database_id).get("engine") or "postgres"
    except m.MetabaseError:
        return "postgres"


def dashboard_tables(ctx: Context, dashboard_id: int) -> dict[int, set[str]]:
    """{database_id: set of lower-case table names} used by the SQL charts on this dashboard."""
    found: dict[int, set[str]] = {}
    for cid in ctx.charts_on(dashboard_id):
        card = m.get_card(cid)
        sql, db = native_sql(card), database_of(card)
        if sql and db:
            found.setdefault(db, set()).update(sqlcheck.tables_in(sql, engine_of(db)))
    return found


def get_sql(ctx: Context, chart_id: int) -> ToolResult:
    if not ctx.owns_chart(chart_id):
        return {"error": "That chart is not on one of the user's dashboards."}
    card = m.get_card(chart_id)
    sql = native_sql(card)
    if sql is None:
        return {"error": QB_MESSAGE}
    return {"id": chart_id, "name": card.get("name"), "sql": sql, "variables": sorted(sqlcheck.tags_in(sql))}


def get_schema(ctx: Context, dashboard_id: int) -> ToolResult:
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    out = []
    for db, names in dashboard_tables(ctx, dashboard_id).items():
        for t in m.db_metadata(db).get("tables", []):
            if (t.get("name") or "").lower() in names:
                out.append(
                    {
                        "table": t["name"],
                        "columns": [
                            {"name": f.get("name"), "type": str(f.get("base_type", "")).replace("type/", "")}
                            for f in t.get("fields", [])
                        ],
                    }
                )
    if not out:
        return {"error": "No SQL charts on this dashboard, so there are no tables to list."}
    return {"dashboard_id": dashboard_id, "tables": out}


def propose_sql(ctx: Context, chart_id: int, new_sql: str | None, explain: str | None = None) -> ToolResult:
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    card = m.get_card(chart_id)
    old = native_sql(card)
    if old is None:
        return {"error": QB_MESSAGE}
    new_sql = (new_sql or "").strip()
    if new_sql == old.strip():
        return {"error": "That is the same SQL the chart already has."}
    db = database_of(card)
    allowed = dashboard_tables(ctx, dashboard_id).get(db, set()) if db is not None else set()
    err = sqlcheck.check(new_sql, old, allowed, engine_of(db))
    if err:
        return {"error": err}
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "sql",
        "chart_id": chart_id,
        "field": "sql",
        "dashboard_id": dashboard_id,
        "chart_name": card.get("name"),
        "old": old,
        "new": new_sql,
        "explain": (explain or "").strip()[:300],
        "warnings": [],
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


DECLARATIONS = [  # what Gemini is told about these tools
    {
        "name": "get_sql",
        "description": (
            "Read the SQL query behind one chart (only charts written in SQL; "
            "query-builder charts cannot be read this way)."
        ),
        "parameters": {
            "type": "object",
            "properties": {"chart_id": {"type": "integer", "description": "The chart to read."}},
            "required": ["chart_id"],
        },
    },
    {
        "name": "get_schema",
        "description": (
            "List the database tables this dashboard's charts use, with their column names and types (no data). "
            "Only these tables may be used in new SQL."
        ),
        "parameters": {
            "type": "object",
            "properties": {"dashboard_id": {"type": "integer", "description": "The dashboard to look at."}},
            "required": ["dashboard_id"],
        },
    },
    {
        "name": "propose_sql",
        "description": (
            "Propose a NEW SQL query for one SQL chart (for example: top 5 only, a different grouping, an extra column). "
            "Read the current SQL with get_sql and the columns with get_schema first. Write ONE complete SELECT statement, "
            "keep every {{variable}} and [[optional clause]] the chart already has, and use only tables from get_schema. "
            "Nothing changes until the user approves."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer"},
                "new_sql": {"type": "string", "description": "The complete new SQL query."},
                "explain": {
                    "type": "string",
                    "description": "One short plain-language sentence: what the new query does differently.",
                },
            },
            "required": ["chart_id", "new_sql", "explain"],
        },
    },
]
