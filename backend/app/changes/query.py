"""Data of query-builder charts: preview on a test-run draft copy, approve with a backup and a stale check.
(Undo is the chart undo: the saved state is the old query and chart settings.)

The proposal keeps the simple descriptions (old_query, new_query: see app/integrations/mbql.py); the real
Metabase query is built from new_query here, with the table's current columns.
"""

from app.changes.drafts import discard_draft, no_backup
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import mbql
from app.integrations import metabase as m
from app.integrations.shapes import database_of

GRAPH_DISPLAYS = ("bar", "line", "area", "row", "combo", "scatter", "waterfall")


def table_fields(card: JsonDict) -> tuple[int, list[JsonDict]] | None:
    """(table id, columns) of a query-builder chart's table, or None if it is not a plain query-builder chart."""
    table_id, db = mbql.table_of(card), database_of(card)
    if table_id is None or db is None:
        return None
    table = next((t for t in m.db_metadata(db).get("tables", []) if t.get("id") == table_id), None)
    return (table_id, table.get("fields") or []) if table else None


def current_text(card: JsonDict) -> str | None:
    """The chart's query in words (as the proposal's old/new text), or None if it cannot be read."""
    tf = table_fields(card)
    spec = mbql.read(card.get("dataset_query") or {}, tf[1]) if tf else None
    return mbql.describe(spec) if spec else None


def _new_card_fields(p: Proposal, live: JsonDict) -> JsonDict:
    """dataset_query and visualization_settings for the new version of the chart."""
    tf = table_fields(live)
    if tf is None:
        raise m.MetabaseError("This chart is no longer a query-builder chart.")
    spec = mbql.check(p["new_query"], tf[1])
    query = mbql.build(spec, tf[0], database_of(live) or 0, tf[1])
    return {"dataset_query": query, "visualization_settings": _viz(live, spec)}


def _viz(live: JsonDict, spec: JsonDict) -> JsonDict:
    """Point the chart's axes (or pie slices) at the columns the new query returns."""
    viz = dict(live.get("visualization_settings") or {})
    dims, metrics = mbql.result_columns(spec)
    if dims and metrics:
        if live.get("display") in GRAPH_DISPLAYS or "graph.dimensions" in viz:
            viz["graph.dimensions"], viz["graph.metrics"] = dims, metrics
        if live.get("display") == "pie" or "pie.dimension" in viz:
            viz["pie.dimension"], viz["pie.metric"] = dims[0], metrics[0]
    return viz


def warnings(live: JsonDict, spec: JsonDict, rows: int) -> list[str]:
    out = []
    display, groups = live.get("display"), len(spec["group_by"])
    if rows == 0:
        out.append("The new query returns no rows, so the chart will be empty.")
    if display == "scalar" and (groups or spec["metric"] == "rows"):
        out.append(
            "This chart shows one number, but the new query returns several rows. "
            "A table or bar chart may suit it better."
        )
    if display in GRAPH_DISPLAYS + ("pie",) and spec["metric"] != "rows" and not groups:
        out.append("The new query returns one number, so this chart type will show a single bar or slice.")
    if display == "pie" and groups > 1:
        out.append("A pie chart can only show one grouping; the second one will be ignored.")
    return out


def preview_query(p: Proposal) -> JsonDict:
    """Copy the chart, give the COPY the new query, and test-run it. The live chart is untouched."""
    live = m.get_card(p["chart_id"])
    if current_text(live) != p["old"]:
        raise m.MetabaseError("This chart's data settings were changed by someone else. Please ask again.")
    fields = _new_card_fields(p, live)
    m.publish("card", p["chart_id"])
    draft = m.copy_card(p["chart_id"])
    p["draft_id"] = draft["id"]
    try:
        m.update_card(draft["id"], fields)
        ran = m.run_card(draft["id"])
        m.publish("card", draft["id"])
    except Exception:
        discard_draft(p)  # never leave a half-made draft behind
        raise
    p["warnings"] = warnings(live, mbql.check(p["new_query"], table_fields(live)[1]), ran["rows"])  # type: ignore[index]
    return {"draft_id": draft["id"]}


def approve_query(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    fresh = m.get_card(p["chart_id"])
    if current_text(fresh) != p["old"]:
        return {
            "status": "stale",
            "message": "This chart's data settings were changed by someone else since the proposal. Please ask again.",
        }
    fields = _new_card_fields(p, fresh)
    p["before_state"] = {
        "dataset_query": fresh["dataset_query"],
        "visualization_settings": fresh.get("visualization_settings"),
    }
    backup_id = backup(f"query_{p['chart_id']}", {"chart_id": p["chart_id"], **p["before_state"]})
    m.update_card(p["chart_id"], fields)
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_id": backup_id}
