"""Gemini tools for query-builder charts: read a chart's query as a simple description, propose a new one.

Gemini never sees or writes Metabase's own query format; app/integrations/mbql.py translates both ways.
"""

import uuid

from app.ai.intent import wants
from app.ai.tools import tables as _tables
from app.ai.tools.build import (
    chart_period_error,
    dropped_part,
    every_measure_sum,
    missing_measure,
    query_fields,
    top_n_flip,
    unasked_formula,
    unpicked_condition,
)
from app.ai.tools.context import Context, asks_bar_stack, mentioned
from app.ai.tools.values import match_values
from app.changes import query as query_changes
from app.changes.query import table_fields
from app.core.types import JsonDict, ToolResult
from app.integrations import mbql
from app.integrations import metabase as m
from app.integrations.shapes import database_of, native_sql

SQL_CHART = "This chart is written in SQL: use get_sql and propose_sql to change its data."
ADVANCED = (
    "This chart's query uses advanced options (custom columns, several steps, or a join that is not a plain join "
    "on one column), so its data cannot be edited here. Its title, chart type and position can still be changed."
)


def _columns(fields: list[dict], spec: dict | None = None, lookup: mbql.Lookup | None = None) -> list[dict]:
    """The chart table's columns, and those of its joined tables as "<alias>.<column>"."""
    out = [{"name": f["name"], "kind": mbql.kind_of(f)} for f in fields]
    joins = (spec or {}).get("joins") or []
    for j in joins if isinstance(joins, list) else []:  # also an unchecked query: show what it could use
        t = lookup(j.get("table_id") or j.get("table")) if lookup and isinstance(j, dict) else None
        if t is not None:
            alias = j.get("alias") or t["name"].split(".")[-1]
            out += [{"name": f"{alias}.{f['name']}", "kind": mbql.kind_of(f)} for f in t["fields"]]
    return out


def _readable(ctx: Context, chart_id: int) -> tuple[dict, tuple[int, list[dict]], dict] | dict:
    """(card, (table id, columns), description), or a ToolResult error."""
    if not ctx.owns_chart(chart_id):
        return {"error": "That chart is not on one of the user's dashboards."}
    card = m.get_card(chart_id)
    if native_sql(card) is not None:
        return {"error": SQL_CHART}
    tf = table_fields(card)
    spec = query_changes.read(card) if tf else None
    if tf is None or spec is None:
        return {"error": ADVANCED}
    return card, tf, spec


def get_query(ctx: Context, chart_id: int) -> ToolResult:
    found = _readable(ctx, chart_id)
    if isinstance(found, dict):
        return found
    card, (_, fields), spec = found
    lookup = _tables.lookup(ctx, database_of(card) or 0)
    return {
        "id": chart_id,
        "name": card.get("name"),
        "query": spec,
        "in_words": mbql.describe(spec),
        "columns": _columns(fields, spec, lookup),
        "joins": "Other tables can be joined (see get_tables): add joins [{table, left, right}].",
    }


def propose_query(ctx: Context, chart_id: int, query: dict | None, explain: str | None = None) -> ToolResult:
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    found = _readable(ctx, chart_id)
    if isinstance(found, dict):
        return found
    card, (table_id, fields), old = found
    lookup = _tables.lookup(ctx, database_of(card) or 0, table_id)  # joins: tables the user may query, same schema
    try:
        new = mbql.check(query, fields, lookup, (lookup(table_id) or {}).get("name"))
    except mbql.QueryError as e:
        return {"error": str(e), "columns": _columns(fields, query if isinstance(query, dict) else None, lookup)}
    base = lookup(table_id)
    name = str(card.get("name") or "")
    bad = match_values(new, fields, ctx)
    if bad:
        return {"error": bad}
    wrong = (
        top_n_flip(ctx.said, old, new, name)
        or missing_measure(ctx, new, "", [str(c.get("name")) for c in ctx.charts_on(dashboard_id).values()])
        or (every_measure_sum(ctx, dashboard_id, base, new, name) if base else None)
        or (unpicked_condition(ctx, dashboard_id, base, new, explain or "") if base else None)
        or dropped_part(ctx.said, new, query_fields(lookup, fields, new))
        or unasked_formula(ctx.heard(), new)
        or chart_period_error(ctx, new)
    )
    if wrong:
        return {"error": wrong}
    if wants(ctx, "stacked_bars", lambda: asks_bar_stack(ctx.said)):
        stack = stack_split_error(ctx.said, old, new)
        if stack:
            return {"error": stack}
        new.setdefault("stacked", "stacked")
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
        "counted": _tables.things(base) if base else None,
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


def stack_split_error(said: str, old: JsonDict, new: JsonDict) -> str | None:
    """Stacking by a split the user named ("stacked by segment") keeps the chart's data and adds only that group_by.
    QA T155: "stacked by status" on a chart already by status became "count by month and status"."""
    og = [g["column"] for g in old.get("group_by") or []]
    ng = [g["column"] for g in new.get("group_by") or []]
    added = ng[len(og) :]
    rest = ("metric", "column", "filters", "sort", "limit", "more")

    def link(j: JsonDict) -> tuple:
        return (str(j.get("table")).lower(), j.get("left"), j.get("right"))

    kept = {link(j) for j in old.get("joins") or []} <= {link(j) for j in new.get("joins") or []}  # a join may be
    same = ng[: len(og)] == og and kept and all(old.get(k) == new.get(k) for k in rest)  # added for the split
    named = [c for c in added if mentioned(c.split(".")[-1].replace("_", " "), said)]
    if same and added and named == added:
        return None
    by = f'"{mbql.describe(old)}"'
    if not added or not named:
        return (
            f"The user asked for stacked bars. This chart is {by}: "
            + ("it already splits by what they named, so it draws one series and there is nothing to stack"
               if any(mentioned(c.split(".")[-1].replace("_", " "), said) for c in og) else
               "stacking it needs a second split")  # fmt: skip
            + ". Do not change its data on your own: tell the user, and ASK which split to stack by (for example "
            "a status or segment column)."
        )
    return (
        f"For stacked bars keep the chart's data exactly ({by}) and only add the split the user named as the last "
        "group_by; change nothing else."
    )


_QUERY_SCHEMA = {
    "type": "object",
    "description": "The COMPLETE new query (start from get_query's query and change only what the user asked).",
    "properties": {
        "metric": {"type": "string", "enum": list(mbql.METRICS), "description": "rows = no summary, list the rows."},
        "column": {"type": "string", "description": "Column the metric uses (not for count or rows)."},
        "formula": {
            "type": "string",
            "description": "Instead of column, a calculation of number columns: "
            '+ - * / and brackets, e.g. "quantity * unit_price" (revenue when only a unit price is stored) '
            'or "price + freight_value". With sum, avg, min or max. No SQL needed.',
        },
        "label": {"type": "string", "description": 'Name shown for a formula measure, e.g. "Revenue".'},
        "group_by": {
            "type": "array",
            "description": (
                "0 to 2 columns. unit only for date columns: hour, day, week, month, quarter, year; or a part of the "
                "date, all of one kind together: day-of-week (weekday), hour-of-day, month-of-year, day-of-month, "
                "week-of-year, quarter-of-year."
            ),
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
        "more": {
            "type": "array",
            "description": "More measures in the SAME chart, when the user asks for two or three in one chart "
            '("orders and revenue per month"): [{metric, column, as}]. The first measure is metric/column above. '
            "as = bar, line or area: with display 'combo' each measure is drawn that way (orders as bars, revenue "
            "as a line). Never drop a measure the user asked for, and never title a chart with one it does not build.",
            "items": {
                "type": "object",
                "properties": {"metric": {"type": "string"}, "column": {"type": "string"}, "formula": {"type": "string"},
                               "label": {"type": "string"}, "as": {"type": "string"}},  # fmt: skip
                "required": ["metric"],
            },
        },
        "as": {
            "type": "string",
            "description": "With display 'combo': how the first measure is drawn (bar/line/area).",
        },
        "limit": {"type": "integer", "description": "Show only this many rows (for example 5 for a top 5)."},
        "then_sort": {
            "type": "string",
            "enum": ["asc", "desc"],
            "description": "With sort by the metric and a "
            "limit: keep that top N and show it in this order (a top 10 shown lowest first).",
        },
        "joins": {
            "type": "array",
            "description": "Other tables to bring in (left join, at most 3), e.g. the customer's name for "
            "customer_id: [{table: 'customers', left: 'customer_id', right: 'id'}]. left = a column of this table "
            "(or 'alias.column' of an earlier join), right = the joined table's column. Joined columns are then "
            "named 'alias.column' (alias = the table's own name), e.g. group_by [{column: 'customers.name'}].",
            "items": {
                "type": "object",
                "properties": {
                    "table": {"type": "string"},
                    "left": {"type": "string"},
                    "right": {"type": "string"},
                    "alias": {"type": "string"},
                },
                "required": ["table", "left", "right"],
            },
        },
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
