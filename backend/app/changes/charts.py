"""Chart settings (title, chart type, description): rules, warnings, and preview -> approve -> undo."""

from app.changes.drafts import discard_draft, no_backup
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import metabase as m

ALLOWED_DISPLAY = {"bar", "line", "area", "row", "pie", "scatter", "combo", "table", "scalar", "funnel", "waterfall"}


BACKUP_FIELDS = ("name", "description", "display", "visualization_settings")


def column_kind(col: JsonDict) -> str:
    t = str(col.get("effective_type") or col.get("base_type") or "")
    if any(x in t for x in ("Date", "Time")):
        return "time"
    if any(x in t for x in ("Integer", "Float", "Decimal", "Number")):
        return "number"
    return "text"


def display_warnings(card: JsonDict, display: str | None) -> list[str]:
    """Plain-words warnings when a chart type is unlikely to suit the chart's columns. Empty list = looks fine."""
    meta = card.get("result_metadata") or []
    if not meta or display == "table":
        return []
    kinds = [column_kind(c) for c in meta]
    out = []
    if display == "scalar":
        if len(meta) > 1:
            out.append(
                f"A number tile shows a single value, but this chart has {len(meta)} columns. Only the first value would show."
            )
        return out
    if len(meta) < 2:
        return [f"A {display} chart needs at least two columns (a category and a number). This chart has {len(meta)}."]
    if display == "scatter":
        if kinds.count("number") < 2:
            out.append("A scatter chart needs two numeric columns, and this chart has fewer.")
        return out
    if "number" not in kinds:
        out.append("This chart has no numeric column, so a {} chart will have nothing to measure.".format(display))
    if display in ("line", "area") and kinds[0] == "text":
        out.append(
            "A line joins points in order. Over text categories (not dates or numbers) it can mislead, "
            "and a bar chart may read better."
        )
    if display in ("funnel", "waterfall") and kinds[0] != "text":
        out.append(f"A {display} chart works best with steps or categories in the first column.")
    if display == "pie":
        n = m.card_row_count(card["id"])
        if n is not None and n > 8:
            out.append(f"A pie chart with {n} slices is hard to read. A bar chart may work better.")
    return out


def preview_chart(p: Proposal) -> JsonDict:
    """Copy the chart and apply the change to the COPY only. The live chart is untouched.
    The screen then shows the original (Before) and the draft (After)."""
    m.publish("card", p["chart_id"])
    draft = m.copy_card(p["chart_id"])
    p["draft_id"] = draft["id"]
    try:
        m.update_card(draft["id"], {p["field"]: p["new"]})
        m.publish("card", draft["id"])
    except Exception:
        discard_draft(p)  # never leave a half-made draft behind
        raise
    return {"draft_id": draft["id"]}


def approve_chart(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    fresh = m.get_card(p["chart_id"])
    if fresh.get(p["field"]) != p["old"]:
        return {
            "status": "stale",
            "message": f"This chart's {p['field']} was changed by someone else since the proposal. Please ask again.",
        }
    p["before_state"] = {k: fresh.get(k) for k in BACKUP_FIELDS}
    backup_id = backup(f"chart_{p['chart_id']}", p["before_state"])
    m.update_card(p["chart_id"], {p["field"]: p["new"]})
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_id": backup_id}


def undo_chart(p: Proposal) -> JsonDict:
    """Put the saved fields back. Also used for SQL and query changes: their saved state is the old query.
    A title, type or description change puts back only that field, so a later edit of another field is kept."""
    saved = p["before_state"]
    only = (p.get("kind") or "chart") == "chart" and p.get("field") in saved
    m.update_card(p["chart_id"], {p["field"]: saved[p["field"]]} if only else saved)
    p["status"] = "undone"
    return {"status": "undone"}
