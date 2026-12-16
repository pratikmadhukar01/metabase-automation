"""Gemini tools: list the dashboard's filters, propose a new default value."""

import uuid

from app.ai.tools.context import Context
from app.changes.dashboard import picks_several, type_name
from app.changes.filters import DATE_HELP, build_default, default_text, find_param, is_date, is_number
from app.core import periods
from app.core.types import ToolResult
from app.integrations import metabase as m


def list_filters(ctx: Context, dashboard_id: int) -> ToolResult:
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    out = []
    for p in ctx.dashboard(dashboard_id).get("parameters", []):
        item = {"name": p.get("name"), "type": p.get("type"), "matches": type_name(p.get("type")),
                "current_default": default_text(p) or "all values"}  # fmt: skip
        several = picks_several(ctx.dashboard(dashboard_id), p)
        if several is not None:
            item["people_can_pick"] = "several values" if several else "one value"
        if not is_date(p) and not is_number(p):
            vals = m.param_values(dashboard_id, p["id"])
            if vals:
                item["example_values"] = vals[:15]
        out.append(item)
    return {"dashboard_id": dashboard_id, "filters": out}


def propose_filter(ctx: Context, dashboard_id: int, filter_name: str, new_value: str | None) -> ToolResult:
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    dash = ctx.dashboard(dashboard_id)
    param = find_param(dash, filter_name)
    if param is None:
        names = ", ".join(str(p.get("name")) for p in dash.get("parameters", [])) or "none"
        return {"error": f"This dashboard has no filter called '{filter_name}'. Its filters: {names}."}
    default, err = build_default(dashboard_id, param, new_value)
    if err:
        return {"error": err}
    if is_date(param) and default is not None:  # BUG-20/38: the period the user named, never the nearest preset
        wrong = periods.mismatch(ctx.said, periods.read(default), lambda p: f'new_value "{periods.words(p)}"')
        if wrong:
            return {"error": wrong}
    old = default_text(param)
    new = default_text({"default": default})
    if old == new:
        return {"error": f"The {param.get('name')} filter is already set to {new or 'all values'}."}
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "filter",
        "chart_id": 0,
        "field": "filter",
        "param_id": param["id"],
        "dashboard_id": dashboard_id,
        "chart_name": f"{param.get('name')} filter",
        "old": old or "All values",
        "new": new or "All values",
        "new_default": default,
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "filter": param.get("name"),
        "from": old or "all values",
        "to": new or "all values",
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


DECLARATIONS = [  # what Gemini is told about these tools
    {
        "name": "list_filters",
        "description": "List the filters of a dashboard (name, type, current default value, example values).",
        "parameters": {
            "type": "object",
            "properties": {"dashboard_id": {"type": "integer", "description": "The dashboard to look at."}},
            "required": ["dashboard_id"],
        },
    },
    {
        "name": "propose_filter",
        "description": (
            "Propose a new DEFAULT value for one dashboard filter (for example City = Mumbai). Nothing changes until the "
            "user approves. Use list_filters first to find the exact filter name. Use new_value 'all' to clear the filter. "
            + DATE_HELP
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": {"type": "integer"},
                "filter_name": {"type": "string", "description": "The filter's name as listed by list_filters."},
                "new_value": {"type": "string", "description": "The value to select, or 'all' to clear."},
            },
            "required": ["dashboard_id", "filter_name", "new_value"],
        },
    },
]
