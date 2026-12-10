"""Gemini tools for query-builder charts: read a chart's query as a simple description, propose a new one.

Gemini never sees or writes Metabase's own query format; app/integrations/mbql.py translates both ways.
"""

import uuid

from app.ai.tools.context import Context
from app.changes.query import table_fields
from app.core.types import ToolResult
from app.integrations import mbql
from app.integrations import metabase as m
from app.integrations.shapes import native_sql

SQL_CHART = "This chart is written in SQL: use get_sql and propose_sql to change its data."
ADVANCED = (
    "This chart's query uses advanced options (joins, custom columns or several steps), so its data cannot be "
    "edited here. Its title, chart type and position can still be changed."
)


def _columns(fields: list[dict]) -> list[dict]:
    return [{"name": f["name"], "kind": mbql.kind_of(f)} for f in fields]


def _readable(ctx: Context, chart_id: int) -> tuple[dict, tuple[int, list[dict]], dict] | dict:
    """(card, (table id, columns), description), or a ToolResult error."""
    if not ctx.owns_chart(chart_id):
        return {"error": "That chart is not on one of the user's dashboards."}
    card = m.get_card(chart_id)
    if native_sql(card) is not None:
        return {"error": SQL_CHART}
    tf = table_fields(card)
    spec = mbql.read(card.get("dataset_query") or {}, tf[1]) if tf else None
    if tf is None or spec is None:
        return {"error": ADVANCED}
    return card, tf, spec


def get_query(ctx: Context, chart_id: int) -> ToolResult:
    found = _readable(ctx, chart_id)
    if isinstance(found, dict):
        return found
    card, (_, fields), spec = found
    return {
        "id": chart_id,
        "name": card.get("name"),
        "query": spec,
        "in_words": mbql.describe(spec),
        "columns": _columns(fields),
    }


def propose_query(ctx: Context, chart_id: int, query: dict | None, explain: str | None = None) -> ToolResult:
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    found = _readable(ctx, chart_id)
    if isinstance(found, dict):
        return found
    card, (_, fields), old = found
    try:
        new = mbql.check(query, fields)
    except mbql.QueryError as e:
        return {"error": str(e), "columns": _columns(fields)}
    old_text, new_text = mbql.describe(old), mbql.describe(new)
    if old_text == new_text:
        return {"error": "That is the same query the chart already has."}
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "query",
        "chart_id": chart_id,
        "field": "query",
        "dashboard_id": dashboard_id,
        "chart_name": card.get("name"),
        "old": old_text,
        "new": new_text,
        "old_query": old,
        "new_query": new,
        "explain": (explain or "").strip()[:300],
        "warnings": [],
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


_QUERY_SCHEMA = {
    "type": "object",
    "description": "The COMPLETE new query (start from get_query's query and change only what the user asked).",
    "properties": {
        "metric": {"type": "string", "enum": list(mbql.METRICS), "description": "rows = no summary, list the rows."},
        "column": {"type": "string", "description": "Column the metric uses (not for count or rows)."},
        "group_by": {
            "type": "array",
            "description": "0 to 2 columns. unit only for date columns: day, week, month, quarter, year.",
            "items": {
                "type": "object",
                "properties": {"column": {"type": "string"}, "unit": {"type": "string"}},
                "required": ["column"],
            },
        },
        "filters": {
            "type": "array",
            "description": "op: = != > >= < <= between contains is-empty not-empty last this. "
            "'last' = last N units (values [N], unit day/week/month/quarter/year); 'this' = current unit.",
            "items": {
                "type": "object",
                "properties": {
                    "column": {"type": "string"},
                    "op": {"type": "string"},
                    "values": {"type": "array", "items": {"type": "string"}},
                    "unit": {"type": "string"},
                },
                "required": ["column", "op"],
            },
        },
        "sort": {
            "type": "object",
            "description": "by: 'metric' or a group-by column; direction: asc or desc.",
            "properties": {"by": {"type": "string"}, "direction": {"type": "string"}},
        },
        "limit": {"type": "integer", "description": "Show only this many rows (for example 5 for a top 5)."},
    },
    "required": ["metric"],
}

DECLARATIONS = [  # what Gemini is told about these tools
    {
        "name": "get_query",
        "description": (
            "Read the query behind one query-builder chart (charts not written in SQL) as a simple description: "
            "metric, column, group_by, filters, sort, limit, plus the table's columns."
        ),
        "parameters": {
            "type": "object",
            "properties": {"chart_id": {"type": "integer", "description": "The chart to read."}},
            "required": ["chart_id"],
        },
    },
    {
        "name": "propose_query",
        "description": (
            "Propose a NEW query for one query-builder chart (for example: top 5 only, group by another column, "
            "a different metric, a filter). Read it with get_query first, then send the COMPLETE new query in the same "
            "shape, changing only what the user asked. Use only columns from get_query. Nothing changes until the "
            "user approves."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer"},
                "query": _QUERY_SCHEMA,
                "explain": {
                    "type": "string",
                    "description": "One short plain-language sentence: what the new query shows differently.",
                },
            },
            "required": ["chart_id", "query", "explain"],
        },
    },
]
