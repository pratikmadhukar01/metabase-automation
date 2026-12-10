"""Gemini tool: propose moving, resizing or removing a chart on the dashboard."""

import uuid

from app.ai.tools.context import Context
from app.changes.layout import (
    LAYOUT_ACTIONS,
    LayoutValidationError,
    apply_layout,
    build_dashboard_layout_payload,
    position_text,
    signature,
)
from app.core.types import ToolResult
from app.integrations.shapes import dashcard_for_chart


def propose_layout(ctx: Context, chart_id: int, action: str) -> ToolResult:
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    if action not in LAYOUT_ACTIONS:
        return {"error": f"Unknown layout action '{action}'. Use one of: {', '.join(LAYOUT_ACTIONS)}."}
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
]
