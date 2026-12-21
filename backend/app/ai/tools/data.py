"""Answers from data: a chart on the dashboard is run as the signed-in user (they see only what Metabase lets them
see) and its result is summed up in code (app/ai/numbers.py). The model only puts those figures into words."""

import json
import re
from datetime import date, datetime
from typing import Any

from app.ai import numbers
from app.ai.tools import tables as _tables
from app.ai.tools.build import _QUERY
from app.ai.tools.context import Context
from app.core.types import JsonDict, ToolResult
from app.integrations import mbql
from app.integrations import metabase as m

SLOW = ("That chart is taking too long to answer right now. Open it on the dashboard to see the figures, or ask me "
        "again in a moment.")  # fmt: skip
FAILED = "That chart could not be read right now. Open it on the dashboard to see the figures."
SLOW_QUESTION = "That question is taking too long to answer right now. Please try again in a moment."
FAILED_QUESTION = "I could not look that up right now. Please try again in a moment."
_RELATIVE = re.compile(r"^(past|next)(\d+)(day|week|month|quarter|year)s?(~)?$", re.I)
_THIS = {"thisday": "today", "thisweek": "this week", "thismonth": "this month", "thisquarter": "this quarter",
         "thisyear": "this year"}  # fmt: skip


def _said(value: Any) -> str:
    """A filter's value as a person says it: "Pune", "Pune, Delhi", "last 30 days", "this month", "2018-01-01 to ..."."""
    vals = value if isinstance(value, list) else [value]
    out = []
    for v in vals:
        s = str(v)
        rel = _RELATIVE.match(s)
        if rel:
            s = f"{'last' if rel[1].lower() == 'past' else 'next'} {rel[2]} {rel[3].lower()}s"
        s = _THIS.get(s.lower(), s.replace("~", " to "))
        out.append(s)
    return ", ".join(out)


def _filters(dash: JsonDict, dc: JsonDict) -> tuple[list[JsonDict], list[str]]:
    """The dashboard's filters set by default that reach this chart: Metabase's parameters, and how to say them."""
    maps = {mp.get("parameter_id"): mp for mp in dc.get("parameter_mappings") or []}
    params, said = [], []
    for p in dash.get("parameters") or []:
        default = p.get("default")
        if default in (None, "", []) or p.get("id") not in maps:
            continue
        params.append({"id": p["id"], "type": p.get("type"), "value": default, "target": maps[p["id"]].get("target")})
        said.append(f"{p.get('name') or p.get('slug')} = {_said(default)}")
    return params, said


def get_chart_data(ctx: Context, chart_id: int, filters: str | None = "dashboard") -> ToolResult:
    """The figures one chart on the user's dashboards shows: with the dashboard's filters (default) or with none."""
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    dash = ctx.dashboard(dashboard_id)
    dc = next((d for d in dash.get("dashcards") or [] if (d.get("card") or {}).get("id") == chart_id), None)
    if dc is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    name = str((dc.get("card") or {}).get("name") or f"chart {chart_id}")
    params, said = _filters(dash, dc)
    overall = str(filters or "").strip().lower() in ("none", "no", "off", "all", "overall", "false")
    used = [] if overall else params

    def run(ps: list[JsonDict]) -> JsonDict:
        got = m.run_dashcard(dashboard_id, dc["id"], chart_id, ps)
        return numbers.summarize(got["cols"], got["rows"])

    try:
        summary = run(used)
        empty_with = None
        if summary.get("kind") == "empty" and used:  # nothing for these filters: say so, and give the whole picture
            empty_with = said
            summary = run([])
            used = []
    except m.QueryFailed:
        return {"error": FAILED}
    except m.MetabaseError as e:
        return {"error": SLOW if "Timeout" in str(e) else FAILED}
    shown_filters = said if used else []
    source = f"{name} ({'; '.join(shown_filters)})" if shown_filters else name
    _read(ctx, source, summary)
    out: JsonDict = {
        "chart": name,
        "filters_used": shown_filters or "none: all the data",
        "summary": summary,
        "today": f"{date.today().day} {date.today().strftime('%b %Y')}",
        "how_to_answer": "Answer in 1 to 3 short sentences with these figures exactly as written (never compute, "
        'round or convert them) and say which filters they are for. "Last month" / "last week" is the last '
        "FINISHED one (last_finished when the latest is not over); say when a figure is only so far. The app adds "
        "the source line.",
    }
    if empty_with:
        out["no_data_with"] = empty_with
        out["how_to_answer"] += " Say first that there is no data with the dashboard's filters (" + "; ".join(
            empty_with) + "); these figures are for all the data."  # fmt: skip
    elif overall and said:
        out["dashboard_filters_not_used"] = said
    if summary.get("kind") == "empty":
        out["how_to_answer"] = "The chart has no data at all. Say so plainly."
    return out


LOOKED_UP = "a quick look at the data (not saved as a chart)"


def _read(ctx: Context, source: str, summary: JsonDict) -> None:
    """Remember what was read and where from: the reply may quote these figures, and names this source if it does."""
    found = numbers.figures(summary)
    ctx.figures |= found
    if source not in ctx.sources:
        ctx.sources.append(source)
    ctx.source_figures[source] = ctx.source_figures.get(source, set()) | found


def _shape(spec: JsonDict) -> str:
    """What a query shows, whatever its order or how many rows it keeps."""
    keep = {k: spec.get(k) for k in ("metric", "column", "formula", "measures", "group_by", "filters", "joins")}
    return json.dumps(keep, sort_keys=True, default=str).lower()


def _chart_showing(ctx: Context, dashboard_id: int, t: JsonDict, spec: JsonDict) -> tuple[int, str] | None:
    """A chart on the dashboard with the same question (table, measure, split, filters): (id, name)."""
    from app.ai.contexts import clean
    from app.changes import query as query_changes

    want = _shape(spec)
    for dc in ctx.dashboard(dashboard_id).get("dashcards") or []:
        card = dc.get("card") or {}
        if not card.get("id") or mbql.table_of(card) != t["table_id"]:
            continue
        try:
            theirs = query_changes.read(card)
        except (m.MetabaseError, mbql.QueryError):
            continue
        if theirs is not None and _shape(theirs) == want:
            return int(card["id"]), clean(str(card.get("name") or ""))
    return None


def _answer(words: str, summary: JsonDict, goes_to: str | None) -> JsonDict:
    return {
        "question": words,
        "summary": summary,
        "today": f"{date.today().day} {date.today().strftime('%b %Y')}",
        "how_to_answer": "Answer in 1 to 3 short sentences with these figures exactly as written (never compute, "
        "round or convert them), in plain words: \"Pune made ₹7.1L last month\", never \"with city set to Pune\". "
        "The app adds the source line and offers to add this as a chart."
        + (f" There is no data in that period: say so plainly with no figure (never \"₹0\" or \"0 orders\"), and "
           f"that the data only goes up to {goes_to}." if goes_to else " Nothing matches: say so plainly."
           if _nothing(summary) else ""),  # fmt: skip
    }


def _nothing(summary: JsonDict) -> bool:
    """No rows, or one total of nothing (a sum over no orders comes back empty or 0)."""
    if summary.get("kind") == "empty":
        return True
    return summary.get("kind") == "number" and re.sub(r"[₹,\s]", "", str(summary.get("value"))) in ("(empty)", "0")


def _data_goes_to(ctx: Context, t: JsonDict, query: Any) -> str | None:
    """The latest date in the data for a lookup with a date period that found nothing: the same question without
    that period, asked for its latest date ("9 Dec 2026"). None when it has no date period or that fails."""
    if not isinstance(query, dict):
        return None
    kinds = {f["name"]: mbql.kind_of(f) for f in t["fields"]}
    flts = [f for f in query.get("filters") or [] if isinstance(f, dict)]
    dated = [f for f in flts if kinds.get(str(f.get("column"))) == "date"]
    if not dated:
        return None
    col = str(dated[0]["column"])
    latest = {"metric": "max", "column": col, "filters": [f for f in flts if f.get("column") != col]}
    if query.get("joins"):
        latest["joins"] = query["joins"]
    try:
        lookup = _tables.lookup(ctx, t["database_id"], t["table_id"])
        spec = mbql.check(latest, t["fields"], lookup, t["name"])
        rows = m.run_query(mbql.build(spec, t["table_id"], t["database_id"], t["fields"], lookup))["rows"]
        d = datetime.fromisoformat(str(rows[0][0]).replace("Z", "+00:00")).date()
    except (mbql.QueryError, m.MetabaseError, IndexError, TypeError, ValueError):
        return None
    return f"{d.day} {d.strftime('%b %Y')}"


def _display_for(spec: JsonDict) -> str:
    """How the answer would be drawn as a chart: a number, a line over time, or bars."""
    group = spec.get("group_by") or []
    if not group:
        return "scalar"
    first = group[0] if isinstance(group[0], dict) else {"column": group[0]}
    return "line" if first.get("unit") in ("day", "week", "month", "quarter", "year") else "bar"


def ask_data(ctx: Context, dashboard_id: int, table: str | None = None, query: JsonDict | None = None,
             title: str | None = None) -> ToolResult:  # fmt: skip
    """A question no chart on the dashboard answers ("revenue in Pune last week"): a query on any table the user may
    see, run once and saved nowhere, checked like a new chart (columns, values, measures). The answer is offered as
    a chart afterwards: a yes builds exactly this query."""
    from app.ai.tools.build import _chart_spec, plain_words  # build is the home of new-chart checks

    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    name = " ".join(str(title or "").split())[:100] or "Your question"
    spec = _chart_spec(ctx, dashboard_id, {"title": name, "display": "table", "table": table, "query": query})
    if isinstance(spec, str):
        return {"error": spec}
    t = spec["table"]
    same = _chart_showing(ctx, dashboard_id, t, spec["query"])
    if same:  # live: "which city gives us the most money?" looked up while "Revenue per City" shows it
        return {
            "error": f'The chart "{same[1]}" on this dashboard shows this: read it with get_chart_data '
            f"(chart_id {same[0]}), so the answer matches the dashboard."
        }
    try:
        dq = mbql.build(spec["query"], t["table_id"], t["database_id"], t["fields"],
                        _tables.lookup(ctx, t["database_id"], t["table_id"]))  # fmt: skip
        got = m.run_query(dq)
    except mbql.QueryError as e:
        return {"error": str(e)}
    except m.QueryFailed:
        return {"error": FAILED_QUESTION}
    except m.MetabaseError as e:
        return {"error": SLOW_QUESTION if "Timeout" in str(e) else FAILED_QUESTION}
    summary = numbers.summarize(got["cols"], got["rows"])
    goes_to = _data_goes_to(ctx, t, query) if _nothing(summary) else None
    if goes_to:  # live: "how much did Mumbai make last week?" -> "₹0", the data ended on 9 Dec: no figure to say
        summary = {"kind": "nothing in this period", "data_goes_to": goes_to}
    words = plain_words(spec["words"], t)
    found = numbers.figures(summary)
    _read(ctx, LOOKED_UP, summary)
    display = _display_for(spec["query"])
    if goes_to:  # a chart of a period with no data shows nothing: not offered
        return _answer(words, summary, goes_to)
    # offered as a chart: a yes builds exactly this query. A later look under the same title replaces an earlier one
    # (live: looked up without Pune, then with it: the offer was the one without); one the reply does not quote is
    # dropped by the agent (with_source)
    ctx.offered[:] = [o for o in ctx.offered if o["title"].lower() != name.lower()]
    ctx.offered.append({"title": name, "display": display, "explain": words, "figures": found,
                        "spec": {"title": name, "display": display, "table": table, "query": query}})  # fmt: skip
    return _answer(words, summary, goes_to)


DECLARATIONS = [
    {
        "name": "get_chart_data",
        "description": "Read the figures one chart on the dashboard shows (totals, top and bottom with shares, "
        "changes over time), already written for the user (₹4.2L, 1.2L, 32%). Use it to answer a question about the "
        "data: which is highest, how much, how many, the trend.",
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer", "description": "The chart that answers the question."},
                "filters": {"type": "string", "enum": ["dashboard", "none"],
                            "description": "dashboard (default): with the dashboard's filters; none: all the data, "
                            "when the user asks overall or without filters."},  # fmt: skip
            },
            "required": ["chart_id"],
        },
    },
    {
        "name": "ask_data",
        "description": 'Answer a question about the data that NO chart on the dashboard answers ("revenue in Pune last '
        'week", "orders cancelled this month"): one query on a table the user may see, run once and saved '
        "nowhere. Same table and query shape as propose_new_chart; title: what a chart of it would be called.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": {"type": "integer", "description": "The dashboard (always the open one)."},
                "table": {"type": "string", "description": "A table from TABLES / get_tables, named as listed."},
                "query": _QUERY,
                "title": {"type": "string", "description": "A short title, as for a chart of this answer."},
            },
            "required": ["dashboard_id", "table", "query", "title"],
        },
    },
]
