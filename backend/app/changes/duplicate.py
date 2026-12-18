"""Copies: a chart copied onto the dashboard (also how new charts are made) and whole-dashboard copies."""

from app.changes import query as query_changes
from app.changes.drafts import _drop_draft_dashboard, _in_copy, discard_draft, no_backup
from app.changes.layout import add_dashcard, build_dashboard_layout_payload, signature
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import metabase as m
from app.integrations.shapes import clean_dashcards, dashcard_for_chart, native_sql, with_sql


def prepare_duplicate_chart(p: Proposal, live: JsonDict) -> JsonDict:
    """Make the chart copy (new title, type or SQL) and test-run new SQL. Sets p["new_card_id"].
    The caller deletes the copy (discard_draft) if anything later fails."""
    if dashcard_for_chart(live, p["chart_id"]) is None:
        raise m.MetabaseError("That chart is no longer on the dashboard.")
    card = m.copy_card(p["chart_id"])
    p["new_card_id"] = card["id"]  # copy_card never puts the copy inside a dashboard
    src_card = m.get_card(p["chart_id"])
    fields = {"name": p["new_title"]}
    if p["new_display"] and p["new_display"] != src_card.get("display"):
        fields["display"] = p["new_display"]
    if p.get("new_sql"):  # a new chart: same chart, new query
        if native_sql(src_card) is None:
            raise m.MetabaseError("Only SQL charts can get new SQL.")
        fields["dataset_query"] = with_sql(src_card["dataset_query"], p["new_sql"])
        fields["visualization_settings"] = {}  # the old axis/column settings do not fit new columns
    if p.get("new_query"):  # a copy of a query-builder chart with other data ("only 2017")
        fields.update(query_changes._new_card_fields(p, src_card))
    m.update_card(card["id"], fields)
    if p.get("new_query"):
        rows = m.run_card(card["id"])["rows"]
        shown = dict(src_card, display=fields.get("display") or src_card.get("display"))
        p["warnings"] = list(p.get("warnings") or []) + query_changes.warnings(shown, p["new_query"], rows)
    if p.get("new_sql"):
        try:
            ran: JsonDict | None = m.run_card(card["id"])
        except m.QueryFailed as e:
            if "param" not in str(e).lower() and "required" not in str(e).lower():
                raise
            ran = None
        if ran is None:
            p["warnings"] = [
                "The new chart could not be test-run here because it needs a filter value. Check the preview carefully."
            ]
        elif ran["rows"] == 0:
            p["warnings"] = ["The new query returns no rows."]
    return card


def preview_duplicate_chart(p: Proposal) -> JsonDict:
    """Copy the chart, then show it added to a draft copy of the dashboard."""
    live = m.get_dashboard(p["dashboard_id"])
    try:
        card = prepare_duplicate_chart(p, live)
        draft = m.copy_dashboard(p["dashboard_id"], f"[Draft] {live.get('name', 'Dashboard')}")
        p["draft_id"] = draft["id"]
        p["draft_deep"] = bool(draft.get("deep_copy"))
        p["draft_cards"] = draft.get("card_ids") or []  # a deep copy's chart copies, deleted with it
        copy = m.get_dashboard(draft["id"])
        copy_src = _in_copy(live, copy, p["chart_id"])
        payload = build_dashboard_layout_payload(copy, add_dashcard(copy["dashcards"], card["id"], like=copy_src))
        m.update_dashboard(draft["id"], payload)
        m.publish_dashboard(draft["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": p["draft_id"]}


def approve_duplicate_chart(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    fresh = m.get_dashboard(p["dashboard_id"])
    if signature(fresh["dashcards"]) != p["old_sig"]:
        return {
            "status": "stale",
            "message": "The dashboard was changed by someone else since the proposal. Please ask again.",
        }
    src = dashcard_for_chart(fresh, p["chart_id"])
    payload = build_dashboard_layout_payload(fresh, add_dashcard(fresh["dashcards"], p["new_card_id"], like=src))
    p["before_state"] = {"dashcards": clean_dashcards(fresh["dashcards"]), "new_card_id": p["new_card_id"]}
    backup_id = backup(f"duplicate_chart_{p['dashboard_id']}", p["before_state"])
    m.update_dashboard(p["dashboard_id"], payload)
    p["before_state"]["after_sig"] = signature(m.get_dashboard(p["dashboard_id"])["dashcards"])
    _drop_draft_dashboard(p, keep=[p["new_card_id"]])  # the chart copy stays: it is now on the live dashboard
    p["draft_id"] = None
    p["status"] = "applied"
    return {"status": "applied", "backup_id": backup_id}


def undo_duplicate_chart(p: Proposal) -> JsonDict:
    fresh = m.get_dashboard(p["dashboard_id"])
    payload = build_dashboard_layout_payload(fresh, p["before_state"]["dashcards"])
    m.update_dashboard(p["dashboard_id"], payload)
    m.delete_card(p["before_state"]["new_card_id"])
    p["status"] = "undone"
    return {"status": "undone"}


def preview_duplicate_dashboard(p: Proposal) -> JsonDict:
    """Deep-copy the dashboard. The copy is the 'After'. It becomes the user's after Approve."""
    live = m.get_dashboard(p["dashboard_id"])
    where = p.get("collection_id") or live.get("collection_id")
    copy = m.copy_dashboard(p["dashboard_id"], p["new_title"], deep=True, collection_id=where)
    p["draft_id"] = p["new_dashboard_id"] = copy["id"]
    try:
        m.publish_dashboard(copy["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": copy["id"]}


def approve_duplicate_dashboard(p: Proposal) -> JsonDict:
    p["before_state"] = {"new_dashboard_id": p["new_dashboard_id"]}
    p["draft_id"] = None  # keep the copy: it is now a real dashboard
    p["status"] = "applied"
    return {"status": "applied", "new_dashboard_id": p["new_dashboard_id"]}


def undo_duplicate_dashboard(p: Proposal) -> JsonDict:
    m.delete_dashboard_with_cards(p["new_dashboard_id"])
    p["status"] = "undone"
    return {"status": "undone"}
