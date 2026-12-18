"""Gemini tools: read a chart's SQL and the tables it may use, propose new SQL."""

import re
import uuid
from typing import Any

from app.ai.tools import tables as _tables
from app.ai.tools.context import Context
from app.core.types import ToolResult
from app.integrations import metabase as m
from app.integrations.shapes import database_of, native_sql
from app.safety import sqlcheck

QB_MESSAGE = "This chart is built with the query builder, not SQL: use get_query and propose_query to change its data."
QB_NEW_CHART = (
    "This chart is built with the query builder, so a new chart with its own SQL cannot be based on it. "
    "For a new chart, use propose_new_chart (a table from get_tables and a query: no SQL needed); to change this "
    "chart's own data, use propose_query; for a copy of it with other data, propose_duplicate_chart with new_query."
)


_LAST_ORDER = re.compile(
    r"\border\s+by\s+(.+?)(?:\s+(asc|desc))?(?:\s+nulls\s+\w+)?\s+limit\s+(\d+)\s*;?\s*$", re.I | re.S
)


def sql_top_n_flip(said: str, old: str, new: str, title: str) -> str | None:
    """BUG-43 in SQL (QA T160): "sort the Top 10 categories smallest to largest" became ORDER BY revenue ASC
    LIMIT 10, the 10 smallest. The top 10 are kept by sorting the old query's rows in an outer SELECT."""
    from app.ai.tools.build import _PICK_SMALLEST

    a, b = _LAST_ORDER.search(old or ""), _LAST_ORDER.search(new or "")
    if not (a and b) or _PICK_SMALLEST.search(said) or a.group(3) != b.group(3):
        return None
    if (a.group(2) or "asc").lower() != "desc" or (b.group(2) or "asc").lower() != "asc":
        return None
    n, by = b.group(3), b.group(1).strip()
    return (
        f"ORDER BY {by} ASC LIMIT {n} picks the {n} SMALLEST, not the top {n}. The user asked only for the order: "
        f"keep the old query as it is and sort its rows outside it: SELECT * FROM (<the old query>) AS top_rows "
        f"ORDER BY {by.split('.')[-1]} ASC. Only if they asked for the smallest/bottom ones is LIMIT on ASC right."
    )


def engine_of(database_id: int | None) -> str:
    if database_id is None:
        return "postgres"
    try:
        return m.get_database(database_id).get("engine") or "postgres"
    except m.MetabaseError:
        return "postgres"


def sql_databases(ctx: Context, dashboard_id: int) -> list[int]:
    """The databases new SQL on this dashboard may run on: the ones its charts use (SQL charts first), else every
    database offered here. Not only SQL charts' (live: a dashboard of query-builder charts could get no SQL chart)."""
    sql_dbs: set[int] = set()
    used: set[int] = set()
    for cid in ctx.charts_on(dashboard_id):
        card = m.get_card(cid)
        db = database_of(card)
        if db is not None:
            used.add(db)
            if native_sql(card):
                sql_dbs.add(db)
    if not used:
        used = set(_tables.dashboard_databases(ctx, dashboard_id))
    return sorted(sql_dbs) + sorted(used - sql_dbs)


def sql_rules(ctx: Context, database_id: int | None) -> tuple[set[str], str | None]:
    """(table names SQL may use on this database, an error when the user may not write SQL there)."""
    if database_id is None or not _tables.can_write_sql(ctx, database_id):
        return set(), _tables.no_sql_message(ctx, database_id)
    return _tables.sql_allowed(ctx, database_id), None


def _sql_twin(ctx: Context, dashboard_id: int, database_id: int | None, sql: str) -> str | None:
    from app.ai.tools.build import sql_twin_error  # build imports this module

    return sql_twin_error(ctx, dashboard_id, database_id, sql)


def get_sql(ctx: Context, chart_id: int) -> ToolResult:
    if not ctx.owns_chart(chart_id):
        return {"error": "That chart is not on one of the user's dashboards."}
    card = m.get_card(chart_id)
    sql = native_sql(card)
    if sql is None:
        return {"error": QB_MESSAGE}
    return {"id": chart_id, "name": card.get("name"), "sql": sql, "variables": sorted(sqlcheck.tags_in(sql))}


def get_schema(ctx: Context, dashboard_id: int, tables: list[Any] | None = None) -> ToolResult:
    """Every table the user may see in Metabase on the database(s) of this dashboard's SQL charts, with column names
    and types (never data). Names are written as the SQL must write them (orders, kaggle.orders)."""
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    dbs = sql_databases(ctx, dashboard_id)
    if not dbs:
        return {
            "error": "No database to write SQL on here: new charts are built with get_tables and propose_new_chart."
        }
    writable = [db for db in dbs if _tables.can_write_sql(ctx, db)]
    if not writable:
        return {"error": _tables.no_sql_message(ctx, dbs[0])}
    found = [t for db in writable for t in _tables.tables_in(ctx, db)]
    if not found:
        return {"error": "Metabase shows this user no tables in this chart's database."}
    out = _tables.listing(
        found, tables, lambda f: {"name": f.get("name"), "type": str(f.get("base_type", "")).replace("type/", "")}
    )
    return {"dashboard_id": dashboard_id, **out}


def _same_sql(a: str, b: str) -> bool:
    def norm(x: str) -> str:
        return re.sub(r"\s+", " ", x).strip().rstrip(";").strip().lower()

    return norm(a) == norm(b)


def propose_sql(ctx: Context, chart_id: int, new_sql: str | None, explain: str | None = None) -> ToolResult:
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    card = m.get_card(chart_id)
    old = native_sql(card)
    if old is None:
        return {"error": QB_MESSAGE}
    new_sql = (new_sql or "").strip()
    if _same_sql(new_sql, old):  # also when only spaces, line breaks or a final ";" differ (v3 live)
        return {"error": "That is the same SQL the chart already has: it would change nothing."}
    db = database_of(card)
    allowed, err = sql_rules(ctx, db)
    err = (
        err
        or sqlcheck.check(new_sql, old, allowed, engine_of(db))
        or _sql_twin(ctx, dashboard_id, db, new_sql)
        or sql_top_n_flip(ctx.said, old, new_sql, str(card.get("name") or ""))
    )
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
            "List the database tables new SQL may use: every table the user may see in Metabase on the SQL charts' "
            "database, with column names and types (no data). Write table names exactly as listed (orders, "
            "kaggle.orders). With many tables only names come back: call again with tables=[...] for their columns."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": {"type": "integer", "description": "The dashboard to look at."},
                "tables": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Only these tables (optional).",
                },
            },
            "required": ["dashboard_id"],
        },
    },
    {
        "name": "propose_sql",
        "description": (
            "Propose a NEW SQL query for one SQL chart (for example: top 5 only, a different grouping, an extra column). "
            "Read the current SQL with get_sql and the columns with get_schema first. Write ONE complete SELECT statement, "
            "keep every {{variable}} and [[optional clause]] the chart already has, and use only tables from get_schema "
            "(named exactly as listed; joins between them are fine). "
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
