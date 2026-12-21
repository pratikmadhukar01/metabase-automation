"""Answers from data: a chart on the dashboard is run as the signed-in user (they see only what Metabase lets them
see) and its result is summed up in code (app/ai/numbers.py). The model only puts those figures into words."""

import re
from datetime import date
from typing import Any

from app.ai import numbers
from app.ai.tools.context import Context
from app.core.types import JsonDict, ToolResult
from app.integrations import metabase as m

SLOW = ("That chart is taking too long to answer right now. Open it on the dashboard to see the figures, or ask me "
        "again in a moment.")  # fmt: skip
FAILED = "That chart could not be read right now. Open it on the dashboard to see the figures."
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
    ctx.figures |= numbers.figures(summary)
    if source not in ctx.sources:
        ctx.sources.append(source)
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
]
