"""Several changes from one message, previewed and approved together (kind "bundle"). All or nothing.

A bundle holds its changes ("items") in order. The SAME steps run twice:
  preview: on a full copy of the dashboard (its charts copied too), so the After shows every change together;
  approve: on the live dashboard, with a backup per change.
Before each change, the change is worked out again on the dashboard as it is at that moment (refresh), because the
earlier changes have already moved things. If any change fails, the ones already made are undone, in reverse order.

"Someone else changed it" is checked once, with a fingerprint of the whole dashboard and its charts: taken at
preview, compared before approve; taken after approve, compared before undo.
"""

import hashlib
import json
import logging
from collections.abc import Callable

from app.changes import build, duplicate
from app.changes.drafts import _in_copy, discard_draft, no_backup, set_focus
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import metabase as m
from app.integrations.shapes import clean_dashcards

log = logging.getLogger(__name__)

MAX_ITEMS = 12  # e.g. 6 charts x (full width + taller)
NOT_IN_BUNDLE = ("duplicate_dashboard", "new_dashboard")  # these make a new dashboard: always on their own
ITEM_KEYS = (
    "tool", "args", "kind", "chart_id", "chart_name", "field", "old", "new", "explain", "warnings",
    # what each change is, for the evals and the history (not needed to apply it: it is worked out again)
    "edit", "new_query", "new_sql", "new_title", "new_display", "layout_action", "arrange", "layout_args", "tab_name",
    "position", "ops", "tiles",
)  # fmt: skip

# (item, target dashboard id, {live chart id: chart id on the target}) -> the change worked out on the target.
# Given by the service (it runs the AI tools); raises MetabaseError when the change no longer fits.
Refresh = Callable[[JsonDict, int, dict[int, int]], Proposal]

# changes that first create a chart (a copy, or a brand new one) before they can be applied
_PREPARE = {"duplicate_chart": duplicate.prepare_duplicate_chart, "new_chart": build.prepare_new_chart}


def fingerprint(dashboard_id: int, by_id: bool = False) -> str:
    """One value for everything a bundle could change: filters, tabs, card places and links, and each chart. Cards
    and tabs are taken without Metabase's ids, which change when an Undo re-adds them (BUG-53); by_id=True is the
    old form, still stored on bundles approved before."""
    dash = m.get_dashboard(dashboard_id)
    charts = []
    for dc in dash.get("dashcards", []):
        cid = (dc.get("card") or {}).get("id")
        if cid:
            card = m.get_card(cid)
            charts.append(
                [cid]
                + [card.get(k) for k in ("name", "display", "description", "dataset_query", "visualization_settings")]
            )
    if by_id:
        body = {
            "parameters": dash.get("parameters") or [],
            "tabs": sorted([t.get("id"), t.get("name"), t.get("position")] for t in dash.get("tabs") or []),
            "dashcards": sorted(clean_dashcards(dash.get("dashcards", [])), key=lambda d: d.get("id") or 0),
            "charts": sorted(charts, key=lambda c: c[0]),
        }
    else:
        tab = {t.get("id"): str(t.get("name")) for t in dash.get("tabs") or []}
        cards = []
        for dc in clean_dashcards(dash.get("dashcards", [])):
            dc = {k: v for k, v in dc.items() if k != "id"}
            dc["dashboard_tab_id"] = tab.get(dc.get("dashboard_tab_id"), "")
            cards.append(json.dumps(dc, sort_keys=True, default=str))
        body = {
            "parameters": dash.get("parameters") or [],
            "tabs": sorted([t.get("name"), t.get("position")] for t in dash.get("tabs") or []),
            "dashcards": sorted(cards),
            "charts": sorted(charts, key=lambda c: c[0]),
        }
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def apply_items(
    items: list[JsonDict], dashboard_id: int, chart_map: dict[int, int], refresh: Refresh, backup: BackupFn
) -> list[Proposal]:
    """Apply every item to one dashboard, in order. Returns the applied changes (with what Undo needs).
    On any failure the changes already made are undone (newest first) and the error is raised."""
    from app.changes import approve, undo  # the per-kind steps (imported here: that module imports this one)

    done: list[Proposal] = []
    current: Proposal | None = None
    try:
        for n, item in enumerate(items, 1):
            current = None
            q = refresh(item, dashboard_id, chart_map)
            q["draft_id"] = None
            current = q
            if q.get("kind") in _PREPARE:
                _PREPARE[q["kind"]](q, m.get_dashboard(dashboard_id))
            out = approve(q, backup)
            if out.get("status") != "applied":
                raise m.MetabaseError(f"Change {n} ({item.get('new')}): {out.get('message') or out.get('status')}")
            done.append(q)
            current = None
    except Exception:
        if current is not None and current.get("new_card_id"):  # a chart made for the change that failed
            try:
                m.delete_card(current["new_card_id"])
            except m.MetabaseError:
                pass
        for q in reversed(done):
            try:
                undo(q)
            except m.MetabaseError as e:  # keep undoing the rest; the backups are in the database
                log.error("bundle rollback: undo of a %s change failed: %s", q.get("kind"), e)
        raise
    return done


def preview_bundle(p: Proposal, refresh: Refresh) -> JsonDict:
    """A full copy of the dashboard with every change applied to it. The live dashboard is untouched."""
    live = m.get_dashboard(p["dashboard_id"])
    p["fingerprint"] = fingerprint(p["dashboard_id"])
    draft = m.copy_dashboard(
        p["dashboard_id"],
        f"[Draft] {live.get('name', 'Dashboard')}",
        deep=True,
        collection_id=live.get("collection_id"),
    )
    p["draft_id"], p["draft_deep"] = draft["id"], True
    p["draft_cards"] = draft.get("card_ids") or []  # its chart copies, deleted with it (also ones taken off it)
    try:
        copy = m.get_dashboard(draft["id"])
        chart_map: dict[int, int] = {}
        for dc in live.get("dashcards", []):
            card = dc.get("card") or {}
            twin = _in_copy(live, copy, card["id"]) if card.get("id") else None
            twin_id = (twin or {}).get("card_id") or ((twin or {}).get("card") or {}).get("id")
            if twin is None or not twin_id:
                continue
            chart_map[card["id"]] = int(twin_id)
            if (twin.get("card") or {}).get("name") != card.get("name"):
                # Metabase names deep copies "X - Duplicate": the After must show the real names
                m.update_card(int(twin_id), {"name": card.get("name")})
        applied = apply_items(p["items"], draft["id"], chart_map, refresh, lambda name, state: 0)
        for item, q in zip(p["items"], applied):  # each line shows its real effect, after the changes before it
            item["old"], item["new"] = q.get("old"), q.get("new")
        p["warnings"] = [w for w in p.get("warnings") or [] if w.startswith("Still in this preview")] + [
            f"{q.get('chart_name') or 'Dashboard'}: {w}" for q in applied for w in q.get("warnings") or []
        ]
        m.publish_dashboard(draft["id"])
    except Exception:
        discard_draft(p)
        raise
    try:  # only how the preview is shown: never fatal
        set_focus(p, applied)
    except m.MetabaseError as e:
        log.warning("could not find the changed charts of a preview: %s", e)
        p["focus"] = None
    return {"draft_id": draft["id"]}


def approve_bundle(p: Proposal, refresh: Refresh, backup: BackupFn = no_backup) -> JsonDict:
    if fingerprint(p["dashboard_id"]) != p["fingerprint"]:
        return {
            "status": "stale",
            "message": "The dashboard was changed by someone else since the preview. Please ask again.",
        }
    applied = apply_items(p["items"], p["dashboard_id"], {}, refresh, backup)
    p["before_state"] = {"applied": applied, "after_fp": fingerprint(p["dashboard_id"])}
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_id": None}


def matches(p: Proposal) -> bool:
    """True while the dashboard is exactly as the approved bundle left it (so Undo is safe)."""
    return p["before_state"]["after_fp"] in (fingerprint(p["dashboard_id"]), fingerprint(p["dashboard_id"], by_id=True))


def undo_bundle(p: Proposal) -> JsonDict:
    from app.changes import undo

    for q in reversed(p["before_state"]["applied"]):
        undo(q)
    p["status"] = "undone"
    return {"status": "undone"}
