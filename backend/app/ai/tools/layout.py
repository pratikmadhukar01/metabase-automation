"""Gemini tools: move, resize or remove one chart (propose_layout), or lay out every chart at once (propose_arrange)."""

import uuid
from typing import Any

from app.ai.tools.context import Context, size_asked, whole_layout
from app.changes.layout import (
    ARRANGE,
    GRID,
    LAYOUT_ACTIONS,
    MAX_PER_ROW,
    LayoutValidationError,
    apply_layout,
    arrange,
    arrange_text,
    build_dashboard_layout_payload,
    position_text,
    signature,
    tab_ids,
    usual_size,
)
from app.core.types import ToolResult
from app.integrations.shapes import dashcard_for_chart


def propose_layout(ctx: Context, chart_id: int, action: str) -> ToolResult:
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    if action not in LAYOUT_ACTIONS:
        return {"error": f"Unknown layout action '{action}'. Use one of: {', '.join(LAYOUT_ACTIONS)}."}
    guard = whole_layout(ctx, dashboard_id, {"chart_id": chart_id, "action": action})
    if guard:
        return {"error": guard}
    dash = ctx.dashboard(dashboard_id)
    dc = dashcard_for_chart(dash, chart_id)
    if dc is None:
        return {"error": "That chart is not on the dashboard any more."}
    after = apply_layout(dash["dashcards"], dc["id"], action)
    try:
        build_dashboard_layout_payload(dash, after)
    except LayoutValidationError as e:
        return {"error": str(e)}
    new_dc = next((x for x in after if x["id"] == dc["id"]), None)
    old_txt, new_txt = position_text(dc), position_text(new_dc)
    if old_txt == new_txt and signature(after) == signature(dash["dashcards"]):
        return {"error": "That would not change anything (the chart is already there, or at its limit)."}
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "layout",
        "chart_id": chart_id,
        "field": "layout",
        "dashboard_id": dashboard_id,
        "chart_name": (dc.get("card") or {}).get("name"),
        "layout_action": action,
        "old_sig": signature(dash["dashcards"]),
        "old": old_txt,
        "new": new_txt,
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "from": old_txt,
        "to": new_txt,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


def propose_arrange(
    ctx: Context,
    dashboard_id: int | None = None,
    per_row: int | None = None,
    height: int | None = None,
    tabs: list[Any] | None = None,
) -> ToolResult:
    """Every chart on the dashboard (or on the named tabs) the same size, per_row to a row, in reading order."""
    if dashboard_id is None or dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    dash = ctx.dashboard(dashboard_id)
    names = [str(t).strip() for t in tabs or [] if str(t).strip()] or None
    try:
        ids = tab_ids(dash.get("tabs") or [], names)
    except ValueError as e:
        return {"error": str(e)}
    try:
        per_row = int(per_row) if per_row is not None else None
        height = int(height) if height is not None else None
    except (TypeError, ValueError):
        return {"error": "per_row and height must be whole numbers."}
    if per_row is not None and not 1 <= per_row <= MAX_PER_ROW:
        return {"error": f"per_row must be 1 to {MAX_PER_ROW} ({GRID} columns: 1 = full width, 2 = half, 3, 4)."}
    if height is not None and not 2 <= height <= 20:
        return {"error": "height must be 2 to 20 rows (6 is the usual chart height)."}
    guard = size_not_asked(ctx, dash, ids, per_row, height)
    if guard:
        return {"error": guard}
    after = arrange(dash["dashcards"], ids, per_row, height)
    try:
        build_dashboard_layout_payload(dash, after)
    except LayoutValidationError as e:
        return {"error": str(e)}
    if signature(after) == signature(dash["dashcards"]):
        return {"error": "The charts are already laid out like that."}
    all_tabs = names is None or len(set(ids)) == len(dash.get("tabs") or [])
    tab_names = [str(t.get("name")) for t in dash.get("tabs") or [] if t["id"] in ids]
    where = "All charts" if all_tabs else f"Charts on {', '.join(tab_names)}"
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "layout",
        "chart_id": 0,  # the whole dashboard, not one chart
        "field": "layout",
        "dashboard_id": dashboard_id,
        "chart_name": where,
        "layout_action": ARRANGE,
        "arrange": {"per_row": per_row, "height": height, "tabs": names, "all_tabs": all_tabs},
        "old_sig": signature(dash["dashcards"]),
        "old": arrange_text(dash, ids),
        "new": arrange_text(dash, ids, per_row, height, after=True),
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "to": ctx.proposals[pid]["new"],
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


def size_not_asked(
    ctx: Context, dash: dict[str, Any], tabs: list[Any], per_row: int | None, height: int | None
) -> str | None:
    """A size the user did not ask for ("why is the last chart not like the others"): the odd charts must join the
    size most charts have, not the other way round. Outside a chat (approve) there is nothing to check."""
    if not ctx.said or size_asked(ctx.said) or size_asked(ctx.last_turn):
        return None
    usual = {usual_size(dash["dashcards"], [t]) for t in tabs}
    if (per_row is None or {u[0] for u in usual} == {per_row}) and (
        height is None or {u[1] for u in usual} == {height}
    ):
        return None
    return (
        "The user did not ask for a size. Leave per_row and height out: each tab then keeps the size most of its "
        "charts already have, and the charts that differ are made like the others."
    )


DECLARATIONS = [  # what Gemini is told about these tools
    {
        "name": "propose_layout",
        "description": (
            "Propose ONE layout change for one chart on the open dashboard: move it, resize it, or remove it from this "
            "dashboard (the chart itself is kept). Nothing changes until the user approves. Actions: "
            + ", ".join(LAYOUT_ACTIONS)
            + "."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer"},
                "action": {"type": "string", "enum": list(LAYOUT_ACTIONS)},
            },
            "required": ["chart_id", "action"],
        },
    },
    {
        "name": "propose_arrange",
        "description": (
            "Propose laying out EVERY chart of the open dashboard at once (or only the charts on the given tabs): the "
            "same width and height for all, per_row charts side by side in each row, in their current order; "
            "headings and text stay full width. One call does it all. Use it, never propose_layout steps, for: all "
            "charts the same size, N charts per row, stack them one after another at full width (per_row 1), tidy up "
            "or distribute the layout. Nothing changes until the user approves."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "per_row": {
                    "type": "integer",
                    "description": (
                        "Charts per row: 1 (full width), 2, 3 or 4. Leave out unless the user gives a size: "
                        "each tab keeps its most common width."
                    ),
                },
                "height": {
                    "type": "integer",
                    "description": "Height of every chart in grid rows (6 is usual). Leave out to keep the most common.",
                },
                "tabs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Names of the tabs to arrange. Leave out for every tab.",
                },
            },
        },
    },
]
