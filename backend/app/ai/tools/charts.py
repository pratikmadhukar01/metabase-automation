"""Gemini tools: list and read charts, propose a title / chart type / description change."""

import re
import uuid

from app.ai.tools.context import Context, summary, tab_rename
from app.ai.tools.format import as_drawn, axis_titles, look_now, propose_tile_display
from app.changes.charts import ALLOWED_DISPLAY, display_warnings
from app.core.types import ToolResult
from app.integrations import metabase as m

ALLOWED_FIELDS = ("display", "name", "description")


def list_charts(ctx: Context, dashboard_id: int) -> ToolResult:
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    return {"dashboard_id": dashboard_id, "charts": list(ctx.charts_on(dashboard_id).values())}


def get_chart(ctx: Context, chart_id: int) -> ToolResult:
    if not ctx.owns_chart(chart_id):
        return {"error": "That chart is not on one of the user's dashboards."}
    dashboard_id = ctx.dashboard_of(chart_id)
    tile = next(
        (dc for dc in ctx.dashboard(dashboard_id).get("dashcards", []) if (dc.get("card") or {}).get("id") == chart_id),
        None,
    ) if dashboard_id is not None else None  # fmt: skip
    card = m.get_card(chart_id)
    out = summary(card, tile)
    titles = axis_titles(as_drawn(dict(tile, card=card)) if tile else card)
    if titles:  # what the axes show now (a default title is Metabase's, from the columns)
        out["axis_titles"] = {k: v or "none shown" for k, v in titles.items()}
    shows = look_now(as_drawn(dict(tile, card=card)) if tile else card)
    if shows:  # what it already does: never "it cannot" for these
        out["shows_now"] = shows
    return out


def propose_change(ctx: Context, chart_id: int, field: str, new_value: str | None) -> ToolResult:
    if not ctx.owns_chart(chart_id):
        return {"error": "That chart is not on one of the user's dashboards."}
    if field not in ALLOWED_FIELDS:
        return {"error": f"Changing '{field}' is not supported yet. Supported: {', '.join(ALLOWED_FIELDS)}."}
    new_value = (new_value or "").strip()
    if field == "display":
        new_value = new_value.lower()
        if new_value not in ALLOWED_DISPLAY:
            return {
                "error": f"'{new_value}' is not a known chart type. Use one of: {', '.join(sorted(ALLOWED_DISPLAY))}."
            }
    if field == "name" and not new_value:
        return {"error": "A chart title cannot be empty."}
    if field == "name" and new_value not in ctx.said:  # a title put back is the exact old one, not a re-cased copy
        # (BUG-48 live: "undo only the rename" gave "Orders Over Time" for "Orders over Time")
        new_value = next((q for q in re.findall(r'"([^"\n]{1,120})"', ctx.earlier) if q.lower() == new_value.lower()),
                         new_value)  # fmt: skip
    if field == "name":
        dashboard_id = ctx.dashboard_of(chart_id)
        guard = tab_rename(ctx, dashboard_id, new_value) if dashboard_id is not None else None
        if guard:
            return {"error": guard}
    card = m.get_card(chart_id)
    if field == "display":  # a tile set up in Metabase's visualizer draws it with its own type: that one changes
        on_tile = propose_tile_display(ctx, card, new_value)
        if on_tile is not None:
            return on_tile
    old = card.get(field)
    if old == new_value:
        was = re.findall(rf'title "([^"\n]{{1,120}})" -> "{re.escape(str(new_value))}"', ctx.earlier) if field == "name" else []
        back = f' It was "{was[0]}" before: to undo that rename, propose new_value "{was[0]}".' if was else ""
        return {"error": f"The chart's {field} is already '{new_value}'.{back} To undo an earlier change, use the old "
                         "value shown for it in RECENT CHANGES (or tell the user to Undo it in History)."}
    pid = uuid.uuid4().hex[:8]
    warnings = display_warnings(card, new_value) if field == "display" else []
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "chart_id": chart_id,
        "field": field,
        "warnings": warnings,
        "dashboard_id": ctx.dashboard_of(chart_id),
        "chart_name": card.get("name"),
        "old": old,
        "new": new_value,
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "chart_id": chart_id,
        "field": field,
        "from": old,
        "to": new_value,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


DECLARATIONS = [  # what Gemini is told about these tools
    {
        "name": "list_charts",
        "description": "List the charts on one of the user's dashboards (id, title, chart type, description).",
        "parameters": {
            "type": "object",
            "properties": {"dashboard_id": {"type": "integer", "description": "The dashboard to look at."}},
            "required": ["dashboard_id"],
        },
    },
    {
        "name": "get_chart",
        "description": "Read one chart's current title, chart type and description.",
        "parameters": {
            "type": "object",
            "properties": {"chart_id": {"type": "integer", "description": "The chart to read."}},
            "required": ["chart_id"],
        },
    },
    {
        "name": "propose_change",
        "description": (
            "Propose ONE change to a chart. This does not change anything: the user must approve it first. "
            "Allowed fields: display (chart type: "
            + ", ".join(sorted(ALLOWED_DISPLAY))
            + "), name (title), description."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer"},
                "field": {"type": "string", "enum": list(ALLOWED_FIELDS)},
                "new_value": {"type": "string", "description": "The new chart type, title or description."},
            },
            "required": ["chart_id", "field", "new_value"],
        },
    },
]
