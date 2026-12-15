"""How a chart looks (kind "format"): number format, colours, values on bars, axis titles, goal line, and a table's
columns and colour rules. All of it lives in the chart's visualization_settings.

A change is a list of steps ("ops"), each one setting or removing ONE setting at a path, e.g.
  {"path": ["column_settings", '["name","sum"]', "number_style"], "had": False, "old": None, "set": True,
   "new": "currency"}
Approve checks that every path still holds what it held at the proposal (else someone else changed it: stale), and
Undo checks it still holds what we set, then puts back only those paths. Other settings are never touched, so an
edit made in Metabase to another part of the chart survives approve and undo.
Preview -> approve (backup first) -> undo, like every change.

A chart can also sit on the dashboard as a tile set up in Metabase's visualizer: that tile keeps its own settings
(dashcard visualization_settings), which win over the chart's. Colours are then changed there too ("tiles": one
entry per tile, ops on the tile's settings), with the same checks and Undo.
"""

import copy
import json
from typing import Any

from app.changes.drafts import discard_draft, no_backup
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import metabase as m
from app.integrations.shapes import clean_dashcards, clean_tabs

FIELD = "visualization_settings"
_ABSENT = object()


def column_key(column: str) -> str:
    """How Metabase 0.65 names a column in column_settings (seen on charts formatted in its own editor)."""
    return json.dumps(["name", column], separators=(",", ":"))


def get_path(settings: JsonDict, path: list[str]) -> Any:
    """The value at a path, or _ABSENT."""
    here: Any = settings
    for key in path:
        if not isinstance(here, dict) or key not in here:
            return _ABSENT
        here = here[key]
    return here


def _set_path(settings: JsonDict, path: list[str], value: Any) -> None:
    here = settings
    for key in path[:-1]:
        if not isinstance(here.get(key), dict):
            here[key] = {}
        here = here[key]
    here[path[-1]] = copy.deepcopy(value)


def _remove_path(settings: JsonDict, path: list[str]) -> None:
    parents = [settings]
    for key in path[:-1]:
        nxt = parents[-1].get(key)
        if not isinstance(nxt, dict):
            return
        parents.append(nxt)
    parents[-1].pop(path[-1], None)
    for i in range(len(path) - 1, 0, -1):  # an emptied {} left behind is removed too
        if parents[i] == {}:
            parents[i - 1].pop(path[i - 1], None)


def op(settings: JsonDict, path: list[str], value: Any = _ABSENT) -> JsonDict:
    """One step: set path to value, or remove it (value left out). Records what was there before."""
    now = get_path(settings, path)
    return {
        "path": list(path),
        "had": now is not _ABSENT,
        "old": None if now is _ABSENT else copy.deepcopy(now),
        "set": value is not _ABSENT,
        "new": None if value is _ABSENT else copy.deepcopy(value),
    }


def changes_anything(ops: list[JsonDict]) -> bool:
    return any((o["had"], o["old"]) != (o["set"], o["new"]) for o in ops)


def apply_ops(settings: JsonDict, ops: list[JsonDict], undo: bool = False) -> JsonDict:
    """The settings after the steps (or with them taken back)."""
    out = copy.deepcopy(settings or {})
    for o in reversed(ops) if undo else ops:
        present, value = (o["had"], o["old"]) if undo else (o["set"], o["new"])
        if present:
            _set_path(out, o["path"], value)
        else:
            _remove_path(out, o["path"])
    return out


def _holds(settings: JsonDict, ops: list[JsonDict], after: bool) -> bool:
    """True when every path holds what it held before the change (after=False) or what the change set (after=True)."""
    for o in ops:
        present, value = (o["set"], o["new"]) if after else (o["had"], o["old"])
        now = get_path(settings or {}, o["path"])
        if (now is not _ABSENT) != present or (present and now != value):
            return False
    return True


def _tile_settings(dash: JsonDict, dashcard_id: int) -> JsonDict | None:
    dc = next((d for d in dash.get("dashcards", []) if d.get("id") == dashcard_id), None)
    return None if dc is None else (dc.get(FIELD) or {})


def _tiles_hold(p: Proposal, after: bool) -> bool:
    for t in p.get("tiles") or []:
        now = _tile_settings(m.get_dashboard(t["dashboard_id"]), t["dashcard_id"])
        if now is None or not _holds(now, t["ops"], after):
            return False
    return True


def _put_tiles(p: Proposal, undo: bool = False) -> None:
    """Apply (or take back) the tiles' ops: one save per dashboard, every other tile left as it is."""
    by_dash: dict[int, list[JsonDict]] = {}
    for t in p.get("tiles") or []:
        by_dash.setdefault(t["dashboard_id"], []).append(t)
    for dashboard_id, tiles in by_dash.items():
        fresh = m.get_dashboard(dashboard_id)
        dashcards = clean_dashcards(fresh.get("dashcards", []))
        for t in tiles:
            for dc in dashcards:
                if dc.get("id") == t["dashcard_id"]:
                    dc[FIELD] = apply_ops(dc.get(FIELD) or {}, t["ops"], undo=undo)
        m.update_dashboard(dashboard_id, {"dashcards": dashcards, "tabs": clean_tabs(fresh.get("tabs") or [])})


def preview_format(p: Proposal) -> JsonDict:
    """A copy of the chart with the new look. The live chart is untouched."""
    m.publish("card", p["chart_id"])
    draft = m.copy_card(p["chart_id"])
    p["draft_id"] = draft["id"]
    try:
        m.update_card(draft["id"], {FIELD: apply_ops(draft.get(FIELD) or {}, p["ops"])})
        m.publish("card", draft["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": draft["id"]}


def approve_format(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    fresh = m.get_card(p["chart_id"])
    if not _holds(fresh.get(FIELD) or {}, p["ops"], after=False) or not _tiles_hold(p, after=False):
        return {
            "status": "stale",
            "message": "This chart's look was changed by someone else since the proposal. Please ask again.",
        }
    p["before_state"] = {FIELD: fresh.get(FIELD) or {}}
    if p.get("tiles"):
        p["before_state"]["tiles"] = [
            {
                "dashcard_id": t["dashcard_id"],
                FIELD: _tile_settings(m.get_dashboard(t["dashboard_id"]), t["dashcard_id"]),
            }
            for t in p["tiles"]
        ]
    backup_id = backup(f"chart_{p['chart_id']}", p["before_state"])
    m.update_card(p["chart_id"], {FIELD: apply_ops(fresh.get(FIELD) or {}, p["ops"])})
    _put_tiles(p)
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_id": backup_id}


def matches(p: Proposal) -> bool:
    """True while the settings this change set are still as it left them (so Undo is safe)."""
    return _holds(m.get_card(p["chart_id"]).get(FIELD) or {}, p["ops"], after=True) and _tiles_hold(p, after=True)


def undo_format(p: Proposal) -> JsonDict:
    """Put back only the settings this change set."""
    fresh = m.get_card(p["chart_id"])
    m.update_card(p["chart_id"], {FIELD: apply_ops(fresh.get(FIELD) or {}, p["ops"], undo=True)})
    _put_tiles(p, undo=True)
    p["status"] = "undone"
    return {"status": "undone"}
