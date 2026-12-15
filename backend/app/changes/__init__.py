"""Backend-only steps that DO change Metabase. Never exposed to Gemini.

preview -> (reject | approve) -> undo
Each function works on a proposal dict and updates it in place; the caller saves it to the database.
One file per feature (charts, format, filters, layout, duplicate, sql, query, dashboard, build);
this file sends each proposal to its feature.
"""

from app.changes import build, charts, dashboard, duplicate, filters, format, layout, query, sql
from app.changes.drafts import DASH_KINDS, discard_draft, no_backup
from app.changes.filters import current_filter_text
from app.changes.layout import LayoutValidationError, layout_matches
from app.core.types import BackupFn, JsonDict, Proposal

__all__ = [
    "DASH_KINDS",
    "LayoutValidationError",
    "approve",
    "current_filter_text",
    "discard_draft",
    "layout_matches",
    "preview",
    "undo",
]

_PREVIEW = {
    "sql": sql.preview_sql,
    "query": query.preview_query,
    "dashboard_edit": dashboard.preview_edit,
    "new_chart": build.preview_new_chart,
    "new_dashboard": build.preview_new_dashboard,
    "filter": filters.preview_filter,
    "layout": layout.preview_layout,
    "duplicate_chart": duplicate.preview_duplicate_chart,
    "duplicate_dashboard": duplicate.preview_duplicate_dashboard,
    "format": format.preview_format,
}
_APPROVE = {
    "filter": filters.approve_filter,
    "layout": layout.approve_layout,
    "duplicate_chart": duplicate.approve_duplicate_chart,
    "sql": sql.approve_sql,
    "query": query.approve_query,
    "dashboard_edit": dashboard.approve_edit,
    "new_chart": build.approve_new_chart,
    "new_dashboard": build.approve_new_dashboard,
    "format": format.approve_format,
}
_UNDO = {
    "duplicate_chart": duplicate.undo_duplicate_chart,
    "duplicate_dashboard": duplicate.undo_duplicate_dashboard,
    "layout": layout.undo_layout,
    "filter": filters.undo_filter,
    "dashboard_edit": dashboard.undo_edit,
    "new_chart": duplicate.undo_duplicate_chart,
    "new_dashboard": duplicate.undo_duplicate_dashboard,
    "format": format.undo_format,
}


def preview(p: Proposal) -> JsonDict:
    """Make the preview copy (the "After"). The live chart or dashboard is untouched."""
    return _PREVIEW.get(p.get("kind") or "chart", charts.preview_chart)(p)


def approve(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    """Re-read the real item, save a backup with backup(name, state), then apply the change.
    backup is given by the service (it saves to the database); without it nothing is changed."""
    if p.get("kind") == "duplicate_dashboard":  # nothing live changes: the copy simply becomes a real dashboard
        return duplicate.approve_duplicate_dashboard(p)
    return _APPROVE.get(p.get("kind") or "chart", charts.approve_chart)(p, backup)


def undo(p: Proposal) -> JsonDict:
    """Put back what approve changed (SQL and query-builder changes use the chart undo)."""
    return _UNDO.get(p.get("kind") or "chart", charts.undo_chart)(p)
