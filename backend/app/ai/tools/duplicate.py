"""Gemini tools: propose a copy of a chart (or a new chart from a SQL chart), or a copy of the dashboard."""

import json
import re
import uuid

from app.ai.intent import wants
from app.ai.tools import tables as _tables
from app.ai.tools.context import Context
from app.ai.tools.sql import QB_NEW_CHART, _sql_twin, engine_of, sql_rules
from app.ai.tools.values import match_values
from app.changes.charts import ALLOWED_DISPLAY, display_warnings
from app.changes.layout import signature
from app.core.types import JsonDict, ToolResult
from app.integrations import mbql
from app.integrations import metabase as m
from app.integrations.shapes import database_of, native_sql
from app.safety import sqlcheck


def propose_duplicate_chart(
    ctx: Context,
    chart_id: int,
    new_title: str | None = None,
    new_display: str | None = None,
    new_sql: str | None = None,
    explain: str | None = None,
    is_new_chart: bool = False,
    new_query: dict | None = None,
) -> ToolResult:
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    new_display = (new_display or "").strip().lower() or None
    if new_display and new_display not in ALLOWED_DISPLAY:
        return {
            "error": f"'{new_display}' is not a known chart type. Use one of: {', '.join(sorted(ALLOWED_DISPLAY))}."
        }
    card = m.get_card(chart_id)
    title = (new_title or "").strip() or f"Copy of {card.get('name')}"
    display = new_display or card.get("display")
    new_sql = (new_sql or "").strip() or None
    spec = None
    counted = None
    if new_query:  # live: "copy Total Revenue per Month and make the copy show only 2017" had no way to be built
        if new_sql:
            return {"error": "Give the copy new_sql (a SQL chart) or new_query (a query-builder chart), not both."}
        spec = _copy_query(ctx, chart_id, new_query)
        if "error" in spec:
            return spec
        counted = spec.pop("_counted", None)
    if is_new_chart and not new_sql and spec is None:
        return {
            "error": (
                "A new chart needs its own data, and the user has not said what it should show. "
                "Do NOT guess. Ask the user ONE short "
                "question: what should the chart show (what to count or add up, grouped by what)? Offer 2 or 3 concrete options "
                "based on the columns from get_schema. Then call this tool again with new_sql."
            )
        }
    if new_sql:
        old = native_sql(card)
        if old is None:
            return {"error": QB_NEW_CHART}
        db = database_of(card)
        allowed, err = sql_rules(ctx, db)
        err = err or sqlcheck.check(new_sql, old, allowed, engine_of(db)) or _sql_twin(ctx, dashboard_id, db, new_sql)
        if err:
            return {"error": err}
    dash = ctx.dashboard(dashboard_id)
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "duplicate_chart",
        "chart_id": chart_id,
        "field": "duplicate",
        "dashboard_id": dashboard_id,
        "chart_name": card.get("name"),
        "counted": counted,
        "new_title": title,
        "new_display": display,
        "old_sig": signature(dash["dashcards"]),
        "new_sql": new_sql,
        "new_query": spec,
        "explain": (explain or "").strip()[:300],
        "warnings": display_warnings(card, display) if display != card.get("display") and not new_sql else [],
        "old": "Does not exist yet",
        "new": f'A new chart "{title}" ({display}) added in the first free place on the dashboard'
        + (f": {mbql.describe(spec)}" if spec else ""),
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "to": ctx.proposals[pid]["new"],
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


def _copy_query(ctx: Context, chart_id: int, query: dict) -> JsonDict:
    """The copy's query, checked like propose_query's: {"error": ...} when it cannot be built."""
    from app.ai.tools.query import _columns, _readable

    found = _readable(ctx, chart_id)
    if isinstance(found, dict):
        err = found["error"]
        return {"error": err + " For a copy of a SQL chart with other data, give new_sql instead."
                if native_sql(m.get_card(chart_id)) is not None else err}  # fmt: skip
    card, (table_id, fields), old = found
    lookup = _tables.lookup(ctx, database_of(card) or 0, table_id)
    try:
        spec = mbql.check(query, fields, lookup, (lookup(table_id) or {}).get("name"))
    except mbql.QueryError as e:
        return {"error": f"{e} This chart's own query is {json.dumps(old)}: start from it and change only what "
                "the user asked.", "columns": _columns(fields, query, lookup)}  # fmt: skip
    bad = match_values(spec, fields, ctx)
    if bad:
        return {"error": bad}
    if mbql.describe(spec) == mbql.describe(old):
        return {"error": "That is the same query the chart has: leave new_query out for a plain copy."}
    base = lookup(table_id)
    return dict(spec, _counted=_tables.things(base)) if base else spec


EMPTY_ASK = re.compile(r"\b(empty|blank|no charts?|without (?:any )?charts?|nothing (?:in|on) it)\b", re.I)


def propose_duplicate_dashboard(
    ctx: Context, dashboard_id: int | None = None, new_name: str | None = None
) -> ToolResult:
    if dashboard_id is None or dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    said = ctx.said or ""
    empty = wants(ctx, "empty_dashboard", lambda: bool(EMPTY_ASK.search(said)))
    if empty and not wants(
        ctx, "copy_dashboard", lambda: bool(re.search(r"\b(cop(y|ies)|duplicate|clone)\b", said, re.I))
    ):
        return {"error": "The user asked for a new EMPTY dashboard, not a copy of this one: use propose_new_dashboard "
                "with charts []."}  # fmt: skip  # BUG-125 (live): "a new empty dashboard" became a full copy
    dash = ctx.dashboard(dashboard_id)
    name = (new_name or "").strip() or f"Copy of {dash.get('name')}"
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "duplicate_dashboard",
        "chart_id": 0,
        "field": "duplicate",
        "dashboard_id": dashboard_id,
        "chart_name": "New dashboard",
        "new_title": name,
        "old": "Does not exist yet",
        "new": f'A new dashboard "{name}": a full copy with its own copies of the charts',
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "to": ctx.proposals[pid]["new"],
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


DECLARATIONS = [  # what Gemini is told about these tools
    {
        "name": "propose_duplicate_chart",
        "description": (
            "Propose adding a COPY of an existing chart to the open dashboard, optionally with a new title, "
            "a new chart type and, for a SQL chart, new SQL. This is also how a NEW chart is created: "
            "copy the closest SQL chart and give the copy new SQL and a new title. "
            "Nothing changes until the user approves."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer", "description": "The chart to copy."},
                "new_title": {"type": "string", "description": "Title for the copy (optional)."},
                "new_display": {
                    "type": "string",
                    "description": "Chart type for the copy (optional): " + ", ".join(sorted(ALLOWED_DISPLAY)),
                },
                "new_sql": {
                    "type": "string",
                    "description": (
                        "Optional. Only for a SQL chart: the complete new SQL for the copy, which makes it a NEW "
                        "chart with different data. Same rules as propose_sql (one SELECT, keep the {{variables}}, "
                        "only tables from get_schema, named as listed there)."
                    ),
                },
                "new_query": {
                    "type": "object",
                    "description": (
                        "Optional. Only for a query-builder chart: the COMPLETE query of the copy in the get_query "
                        "shape (read it with get_query, change only what the user asked, e.g. add a filter for 2017)."
                    ),
                },
                "explain": {"type": "string", "description": "One short plain sentence: what the new chart shows."},
                "is_new_chart": {
                    "type": "boolean",
                    "description": (
                        "Set true when the user wants a NEW chart (not just a copy of an existing one). "
                        "A new chart must come with new_sql or new_query, so first make sure you know what it should "
                        "show."
                    ),
                },
            },
            "required": ["chart_id"],
        },
    },
    {
        "name": "propose_duplicate_dashboard",
        "description": (
            "Propose a full copy of the open dashboard as a NEW dashboard (with its own copies of the charts) for the user. "
            "Nothing changes until the user approves."
        ),
        "parameters": {
            "type": "object",
            "properties": {"new_name": {"type": "string", "description": "Name for the new dashboard (optional)."}},
        },
    },
]
