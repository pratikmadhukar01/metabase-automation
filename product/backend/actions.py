"""Backend-only actions that DO change Metabase. Never exposed to Gemini.

preview -> (reject | approve) -> undo
Each function works on a proposal dict and updates it in place; the caller saves it to the database.
"""
import json
import time
from pathlib import Path

import metabase as m
import tools

BACKUP_DIR = Path("backups")
BACKUP_FIELDS = ("name", "description", "display", "visualization_settings")


ALL = "All values"


DASH_KINDS = ("filter", "layout", "duplicate_chart", "duplicate_dashboard")          # proposals whose preview is a draft copy of the whole dashboard


def _is_filter(p):
    return p.get("kind") == "filter"


def _is_layout(p):
    return p.get("kind") == "layout"


def _is_dash_draft(p):
    return p.get("kind") in DASH_KINDS


def _dashcard_for_chart(dash, chart_id):
    return next((dc for dc in dash["dashcards"] if (dc.get("card") or {}).get("id") == chart_id), None)


def _in_copy(live, copy, chart_id):
    """The dashcard in a draft copy that matches a chart on the live dashboard. In a deep copy the charts are new copies
    with new ids, so then the match is by position on the grid."""
    direct = _dashcard_for_chart(copy, chart_id)
    if direct is not None:
        return direct
    src = _dashcard_for_chart(live, chart_id)
    if src is None:
        return None
    pos = lambda dash: {t["id"]: t.get("position") for t in dash.get("tabs") or []}
    live_pos, copy_pos = pos(live), pos(copy)
    for dc in copy["dashcards"]:
        if all(dc.get(k) == src.get(k) for k in ("row", "col", "size_x", "size_y")) \
                and copy_pos.get(dc.get("dashboard_tab_id")) == live_pos.get(src.get("dashboard_tab_id")):
            return dc
    return None


def _drop_draft_dashboard(p, keep=()):
    """Delete the draft dashboard. A deep-copy draft also owns chart copies, which go with it."""
    if p.get("draft_deep"):
        m.delete_dashboard_with_cards(p["draft_id"], keep=set(keep))
    else:
        m.delete_dashboard(p["draft_id"])


def preview_layout(p):
    """Copy the dashboard, then rearrange the COPY. The live dashboard is untouched."""
    live = m.get_dashboard(p["dashboard_id"])
    live_target = _dashcard_for_chart(live, p["chart_id"])
    if live_target is None:
        raise m.MetabaseError("That chart is no longer on the dashboard.")
    # Validate tabs & geometry on the live dashboard before creating a draft in Metabase
    tools.build_dashboard_layout_payload(live, tools.apply_layout(live["dashcards"], live_target["id"], p["layout_action"]))
    draft = m.copy_dashboard(p["dashboard_id"], f"[Draft] {live.get('name', 'Dashboard')}")
    p["draft_id"] = draft["id"]
    p["draft_deep"] = bool(draft.get("deep_copy"))
    try:
        copy = m.get_dashboard(draft["id"])
        target = _in_copy(live, copy, p["chart_id"])
        moved = tools.apply_layout(copy["dashcards"], target["id"], p["layout_action"])
        payload = tools.build_dashboard_layout_payload(copy, moved)
        m.update_dashboard(draft["id"], payload)
        m.publish_dashboard(draft["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": draft["id"]}


def approve_layout(p):
    fresh = m.get_dashboard(p["dashboard_id"])
    if tools.signature(fresh["dashcards"]) != p["old_sig"]:
        return {"status": "stale", "message": "The dashboard layout was changed by someone else since the proposal. Please ask again."}
    target = _dashcard_for_chart(fresh, p["chart_id"])
    if target is None:
        return {"status": "stale", "message": "That chart is no longer on the dashboard."}
    moved = tools.apply_layout(fresh["dashcards"], target["id"], p["layout_action"])
    payload = tools.build_dashboard_layout_payload(fresh, moved)
    p["before_state"] = {
        "dashcards": tools.clean_dashcards(fresh["dashcards"]),
        "tabs": tools.clean_tabs(fresh.get("tabs") or []),
        "after_sig": tools.signature(moved),
    }
    BACKUP_DIR.mkdir(exist_ok=True)
    file = BACKUP_DIR / f"layout_{p['dashboard_id']}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    file.write_text(json.dumps(p["before_state"], indent=2, default=str), encoding="utf-8")
    m.update_dashboard(p["dashboard_id"], payload)
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_file": str(file)}


def layout_matches(p):
    """True while the dashboard is still exactly as our approved change left it (so Undo is safe)."""
    return tools.signature(m.get_dashboard(p["dashboard_id"])["dashcards"]) == p["before_state"]["after_sig"]


def undo_layout(p):
    """Put the saved cards back. A card that was removed no longer has its id, so it is re-added with a new one."""
    fresh = m.get_dashboard(p["dashboard_id"])
    current_ids = {dc["id"] for dc in fresh["dashcards"]}
    restored, fresh_id = [], -1
    for dc in p["before_state"]["dashcards"]:
        dc = dict(dc)
        if dc["id"] not in current_ids:
            dc["id"], fresh_id = fresh_id, fresh_id - 1
        restored.append(dc)
    payload = tools.build_dashboard_layout_payload(fresh, restored)
    m.update_dashboard(p["dashboard_id"], payload)
    p["status"] = "undone"
    return {"status": "undone"}


def _with_default(params, param_id, default):
    """A copy of a dashboard's filter list with one filter's default changed (None clears it)."""
    out = []
    for prm in params:
        prm = dict(prm)
        if prm.get("id") == param_id:
            if default is None:
                prm.pop("default", None)
            else:
                prm["default"] = default
        out.append(prm)
    return out


def _param(dash, param_id):
    return next((x for x in dash.get("parameters", []) if x.get("id") == param_id), None)


def current_filter_text(p):
    prm = _param(m.get_dashboard(p["dashboard_id"]), p["param_id"])
    return (tools.default_text(prm) if prm else None) or ALL


def preview_filter(p):
    """Copy the whole dashboard and set the new filter value on the COPY. The live dashboard is untouched."""
    dash = m.get_dashboard(p["dashboard_id"])
    if _param(dash, p["param_id"]) is None:
        raise m.MetabaseError("That filter no longer exists on the dashboard.")
    draft = m.copy_dashboard(p["dashboard_id"], f"[Draft] {dash.get('name', 'Dashboard')}")
    p["draft_id"] = draft["id"]
    p["draft_deep"] = bool(draft.get("deep_copy"))
    try:
        m.update_dashboard(draft["id"], {"parameters": _with_default(dash["parameters"], p["param_id"], p["new_default"])})
        m.publish_dashboard(draft["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": draft["id"]}


def preview_duplicate_chart(p):
    """Copy the chart, then show it added to a draft copy of the dashboard."""
    live = m.get_dashboard(p["dashboard_id"])
    src = _dashcard_for_chart(live, p["chart_id"])
    if src is None:
        raise m.MetabaseError("That chart is no longer on the dashboard.")
    card = m.copy_card(p["chart_id"])
    p["new_card_id"] = card["id"]
    try:
        if card.get("dashboard_id"):                       # a copy of a Dashboard Question stays inside its dashboard: move it out
            try:
                m.update_card(card["id"], {"dashboard_id": None, "collection_id": live.get("collection_id")})
            except m.MetabaseError:
                pass
        src_card = m.get_card(p["chart_id"])
        fields = {"name": p["new_title"]}
        if p["new_display"] and p["new_display"] != src_card.get("display"):
            fields["display"] = p["new_display"]
        if p.get("new_sql"):                                   # a new chart: same chart, new query
            if tools.native_sql(src_card) is None:
                raise m.MetabaseError("Only SQL charts can get new SQL.")
            fields["dataset_query"] = tools.with_sql(src_card["dataset_query"], p["new_sql"])
            fields["visualization_settings"] = {}              # the old axis/column settings do not fit new columns
        m.update_card(card["id"], fields)
        if p.get("new_sql"):
            try:
                ran = m.run_card(card["id"])
            except m.QueryFailed as e:
                if "param" not in str(e).lower() and "required" not in str(e).lower():
                    raise
                ran = None
            if ran is None:
                p["warnings"] = ["The new chart could not be test-run here because it needs a filter value. Check the preview carefully."]
            elif ran["rows"] == 0:
                p["warnings"] = ["The new query returns no rows."]
        draft = m.copy_dashboard(p["dashboard_id"], f"[Draft] {live.get('name', 'Dashboard')}")
        p["draft_id"] = draft["id"]
        p["draft_deep"] = bool(draft.get("deep_copy"))
        copy = m.get_dashboard(draft["id"])
        copy_src = _in_copy(live, copy, p["chart_id"])
        payload = tools.build_dashboard_layout_payload(copy, tools.add_dashcard(copy["dashcards"], card["id"], like=copy_src))
        m.update_dashboard(draft["id"], payload)
        m.publish_dashboard(draft["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": p["draft_id"]}


def approve_duplicate_chart(p):
    fresh = m.get_dashboard(p["dashboard_id"])
    if tools.signature(fresh["dashcards"]) != p["old_sig"]:
        return {"status": "stale", "message": "The dashboard was changed by someone else since the proposal. Please ask again."}
    src = _dashcard_for_chart(fresh, p["chart_id"])
    payload = tools.build_dashboard_layout_payload(fresh, tools.add_dashcard(fresh["dashcards"], p["new_card_id"], like=src))
    p["before_state"] = {"dashcards": tools.clean_dashcards(fresh["dashcards"]), "new_card_id": p["new_card_id"]}
    BACKUP_DIR.mkdir(exist_ok=True)
    file = BACKUP_DIR / f"duplicate_chart_{p['dashboard_id']}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    file.write_text(json.dumps(p["before_state"], indent=2, default=str), encoding="utf-8")
    m.update_dashboard(p["dashboard_id"], payload)
    p["before_state"]["after_sig"] = tools.signature(m.get_dashboard(p["dashboard_id"])["dashcards"])
    _drop_draft_dashboard(p, keep=[p["new_card_id"]])        # the chart copy stays: it is now on the live dashboard
    p["draft_id"] = None
    p["status"] = "applied"
    return {"status": "applied", "backup_file": str(file)}


def undo_duplicate_chart(p):
    fresh = m.get_dashboard(p["dashboard_id"])
    payload = tools.build_dashboard_layout_payload(fresh, p["before_state"]["dashcards"])
    m.update_dashboard(p["dashboard_id"], payload)
    m.delete_card(p["before_state"]["new_card_id"])
    p["status"] = "undone"
    return {"status": "undone"}


def preview_duplicate_dashboard(p):
    """Deep-copy the dashboard. The copy is the 'After'. It becomes the user's after Approve."""
    live = m.get_dashboard(p["dashboard_id"])
    copy = m.copy_dashboard(p["dashboard_id"], p["new_title"], deep=True, collection_id=live.get("collection_id"))
    p["draft_id"] = p["new_dashboard_id"] = copy["id"]
    try:
        m.publish_dashboard(copy["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": copy["id"]}


def approve_duplicate_dashboard(p):
    p["before_state"] = {"new_dashboard_id": p["new_dashboard_id"]}
    p["draft_id"] = None                                    # keep the copy: it is now a real dashboard
    p["status"] = "applied"
    return {"status": "applied", "new_dashboard_id": p["new_dashboard_id"]}


def undo_duplicate_dashboard(p):
    m.delete_dashboard_with_cards(p["new_dashboard_id"])
    p["status"] = "undone"
    return {"status": "undone"}


def _viz_columns(settings):
    """Column names a chart's saved settings point at (axes, pie slices, ...)."""
    names = set()
    for key, val in (settings or {}).items():
        if key.startswith(("graph.dimensions", "graph.metrics", "pie.", "scalar.field", "table.pivot_column", "table.cell_column")):
            for v in (val if isinstance(val, list) else [val]):
                if isinstance(v, str):
                    names.add(v)
    return names


def preview_sql(p):
    """Copy the chart, give the COPY the new SQL, and test-run it. The live chart is untouched."""
    live = m.get_card(p["chart_id"])
    if tools.native_sql(live) != p["old"]:
        raise m.MetabaseError("This chart's SQL was changed by someone else. Please ask again.")
    m.publish("card", p["chart_id"])
    draft = m.copy_card(p["chart_id"])
    p["draft_id"] = draft["id"]
    try:
        m.update_card(draft["id"], {"dataset_query": tools.with_sql(live["dataset_query"], p["new"])})
        try:
            ran = m.run_card(draft["id"])
        except m.QueryFailed as e:
            if "param" not in str(e).lower() and "required" not in str(e).lower():
                raise
            ran = None                                    # needs a filter value to run; cannot test-run, so say so
        m.publish("card", draft["id"])
    except Exception:
        discard_draft(p)
        raise
    p["warnings"] = sql_warnings(live, ran)
    return {"draft_id": draft["id"]}


def sql_warnings(live, ran):
    if ran is None:
        return ["The new query could not be test-run here because it needs a filter value. Check the preview carefully."]
    out = []
    old_cols = [c.get("name") for c in live.get("result_metadata") or []]
    new_cols = ran["columns"]
    if old_cols and old_cols != new_cols:
        out.append("The columns changed. Before: " + ", ".join(old_cols) + ". After: " + ", ".join(new_cols) + ".")
    gone = sorted(c for c in _viz_columns(live.get("visualization_settings")) if c not in new_cols)
    if gone:
        out.append("The chart's settings use columns the new query no longer returns (" + ", ".join(gone)
                   + "), so the chart may look empty or wrong.")
    if ran["rows"] == 0:
        out.append("The new query returns no rows.")
    return out


def approve_sql(p):
    fresh = m.get_card(p["chart_id"])
    if tools.native_sql(fresh) != p["old"]:
        return {"status": "stale", "message": "This chart's SQL was changed by someone else since the proposal. Please ask again."}
    p["before_state"] = {"dataset_query": fresh["dataset_query"]}
    BACKUP_DIR.mkdir(exist_ok=True)
    file = BACKUP_DIR / f"sql_{p['chart_id']}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    file.write_text(json.dumps({"chart_id": p["chart_id"], **p["before_state"]}, indent=2, default=str), encoding="utf-8")
    m.update_card(p["chart_id"], {"dataset_query": tools.with_sql(fresh["dataset_query"], p["new"])})
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_file": str(file)}


def preview(p):
    """Copy the chart and apply the proposal to the COPY only. The live chart is untouched.
    The screen then shows the original (Before) and the draft (After)."""
    if p.get("kind") == "sql":
        return preview_sql(p)
    if _is_filter(p):
        return preview_filter(p)
    if _is_layout(p):
        return preview_layout(p)
    if p.get("kind") == "duplicate_chart":
        return preview_duplicate_chart(p)
    if p.get("kind") == "duplicate_dashboard":
        return preview_duplicate_dashboard(p)
    m.publish("card", p["chart_id"])
    draft = m.copy_card(p["chart_id"])
    p["draft_id"] = draft["id"]
    try:
        m.update_card(draft["id"], {p["field"]: p["new"]})
        m.publish("card", draft["id"])
    except Exception:
        discard_draft(p)            # never leave a half-made draft behind
        raise
    return {"draft_id": draft["id"]}


def discard_draft(p):
    """Delete whatever preview copies this proposal made (draft dashboard, copied chart, copied dashboard)."""
    kind, errors = p.get("kind"), []
    if p.get("draft_id"):
        try:
            if kind == "duplicate_dashboard":
                m.delete_dashboard_with_cards(p["draft_id"])
            elif _is_dash_draft(p):
                _drop_draft_dashboard(p, keep=[p.get("new_card_id")])
            else:
                m.delete_card(p["draft_id"])
        except m.MetabaseError as e:
            errors.append(e)
        p["draft_id"] = None
    if kind == "duplicate_chart" and p.get("new_card_id"):
        try:
            m.delete_card(p["new_card_id"])
        except m.MetabaseError as e:
            errors.append(e)
        p["new_card_id"] = None
    if errors:
        raise errors[0]


def approve_filter(p):
    fresh = m.get_dashboard(p["dashboard_id"])
    prm = _param(fresh, p["param_id"])
    now = (tools.default_text(prm) if prm else None) or ALL
    if prm is None or now != p["old"]:
        return {"status": "stale",
                "message": "This filter was changed by someone else since the proposal. Please ask again."}
    p["before_state"] = {"parameters": fresh["parameters"]}
    BACKUP_DIR.mkdir(exist_ok=True)
    file = BACKUP_DIR / f"dashboard_{p['dashboard_id']}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    file.write_text(json.dumps(p["before_state"], indent=2, default=str), encoding="utf-8")
    m.update_dashboard(p["dashboard_id"], {"parameters": _with_default(fresh["parameters"], p["param_id"], p["new_default"])})
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_file": str(file)}


def approve(p):
    """Re-read the real chart, back it up, then apply the change to it."""
    if _is_filter(p):
        return approve_filter(p)
    if _is_layout(p):
        return approve_layout(p)
    if p.get("kind") == "duplicate_chart":
        return approve_duplicate_chart(p)
    if p.get("kind") == "duplicate_dashboard":
        return approve_duplicate_dashboard(p)
    if p.get("kind") == "sql":
        return approve_sql(p)
    fresh = m.get_card(p["chart_id"])
    if fresh.get(p["field"]) != p["old"]:
        return {"status": "stale",
                "message": f"This chart's {p['field']} was changed by someone else since the proposal. Please ask again."}
    p["before_state"] = {k: fresh.get(k) for k in BACKUP_FIELDS}
    BACKUP_DIR.mkdir(exist_ok=True)
    file = BACKUP_DIR / f"chart_{p['chart_id']}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    file.write_text(json.dumps(p["before_state"], indent=2, default=str), encoding="utf-8")
    m.update_card(p["chart_id"], {p["field"]: p["new"]})
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_file": str(file)}


def undo(p):
    if p.get("kind") == "duplicate_chart":
        return undo_duplicate_chart(p)
    if p.get("kind") == "duplicate_dashboard":
        return undo_duplicate_dashboard(p)
    if _is_layout(p):
        return undo_layout(p)
    if _is_filter(p):
        m.update_dashboard(p["dashboard_id"], p["before_state"])
        p["status"] = "undone"
        return {"status": "undone"}
    m.update_card(p["chart_id"], p["before_state"])
    p["status"] = "undone"
    return {"status": "undone"}
