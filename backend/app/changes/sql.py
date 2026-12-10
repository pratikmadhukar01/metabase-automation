"""SQL of SQL charts: test-run on a draft copy, warnings, approve. (Undo is the chart undo.)"""

from app.changes.drafts import discard_draft, no_backup
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import metabase as m
from app.integrations.shapes import native_sql, with_sql


def _viz_columns(settings: JsonDict | None) -> set[str]:
    """Column names a chart's saved settings point at (axes, pie slices, ...)."""
    names = set()
    for key, val in (settings or {}).items():
        if key.startswith(
            ("graph.dimensions", "graph.metrics", "pie.", "scalar.field", "table.pivot_column", "table.cell_column")
        ):
            for v in (val if isinstance(val, list) else [val]):
                if isinstance(v, str):
                    names.add(v)
    return names


def preview_sql(p: Proposal) -> JsonDict:
    """Copy the chart, give the COPY the new SQL, and test-run it. The live chart is untouched."""
    live = m.get_card(p["chart_id"])
    if native_sql(live) != p["old"]:
        raise m.MetabaseError("This chart's SQL was changed by someone else. Please ask again.")
    m.publish("card", p["chart_id"])
    draft = m.copy_card(p["chart_id"])
    p["draft_id"] = draft["id"]
    try:
        m.update_card(draft["id"], {"dataset_query": with_sql(live["dataset_query"], p["new"])})
        try:
            ran = m.run_card(draft["id"])
        except m.QueryFailed as e:
            if "param" not in str(e).lower() and "required" not in str(e).lower():
                raise
            ran = None  # needs a filter value to run; cannot test-run, so say so
        m.publish("card", draft["id"])
    except Exception:
        discard_draft(p)
        raise
    p["warnings"] = sql_warnings(live, ran)
    return {"draft_id": draft["id"]}


def sql_warnings(live: JsonDict, ran: JsonDict | None) -> list[str]:
    if ran is None:
        return [
            "The new query could not be test-run here because it needs a filter value. Check the preview carefully."
        ]
    out = []
    old_cols = [c.get("name") for c in live.get("result_metadata") or []]
    new_cols = ran["columns"]
    if old_cols and old_cols != new_cols:
        out.append("The columns changed. Before: " + ", ".join(old_cols) + ". After: " + ", ".join(new_cols) + ".")
    gone = sorted(c for c in _viz_columns(live.get("visualization_settings")) if c not in new_cols)
    if gone:
        out.append(
            "The chart's settings use columns the new query no longer returns ("
            + ", ".join(gone)
            + "), so the chart may look empty or wrong."
        )
    if ran["rows"] == 0:
        out.append("The new query returns no rows.")
    return out


def approve_sql(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    fresh = m.get_card(p["chart_id"])
    if native_sql(fresh) != p["old"]:
        return {
            "status": "stale",
            "message": "This chart's SQL was changed by someone else since the proposal. Please ask again.",
        }
    p["before_state"] = {"dataset_query": fresh["dataset_query"]}
    backup_id = backup(f"sql_{p['chart_id']}", {"chart_id": p["chart_id"], **p["before_state"]})
    m.update_card(p["chart_id"], {"dataset_query": with_sql(fresh["dataset_query"], p["new"])})
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_id": backup_id}
