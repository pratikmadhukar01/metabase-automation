"""Changes to the dashboard itself (kind "dashboard_edit"): add a filter, connect a filter to charts, add a tab,
move charts to another tab, remove a tab (its charts move first), add a heading or text box.
Preview on a draft copy -> approve (backup first) -> undo.

Every change is a small description in p["edit"]; apply_edit() turns it into the dashboard Metabase should save. The
same function runs on the draft copy (preview) and on the live dashboard (approve), so both always match.
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

from app.changes.drafts import _in_copy, discard_draft, no_backup
from app.changes.layout import GRID, signature
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import mbql
from app.integrations import metabase as m
from app.integrations.shapes import clean_dashcards, clean_tabs, dashcard_for_chart, native_sql, template_tags

EDIT_TYPES = (
    "add_filter",
    "connect_filter",
    "add_tab",
    "add_text",
    "rename",
    "remove_filter",
    "move_to_tab",
    "remove_tab",
)  # every kind of dashboard edit
FIRST_TAB = "Overview"  # name of the first tab when a dashboard without tabs gets its first extra tab
OTHER_FIRST_TAB = "Main"  # ... when the new tab itself is called "Overview": two tabs never share a name
PARAM_TYPES = {"text": ("string/=", "string"), "number": ("number/=", "number"), "date": ("date/all-options", "date")}
TAG_FITS = {"text": ("text",), "number": ("number",), "date": ("date",)}  # SQL variable types per filter kind

Finder = Callable[[int], JsonDict | None]  # chart id -> its dashcard on the dashboard being changed


# ---------------------------------------------------------------- filters <-> charts
def column_info(field: JsonDict, table_id: int) -> JsonDict:
    """What a filter needs to know about its column."""
    return {
        "name": field["name"],
        "id": field["id"],
        "table_id": table_id,
        "base_type": field.get("base_type") or "type/*",
        "kind": mbql.kind_of(field),
    }


def link_target(card: JsonDict, column: JsonDict) -> list[Any] | None:
    """How a filter on this column reaches this chart, or None if it cannot.
    Query-builder chart on the same table: the column itself. SQL chart: a {{variable}} with the column's name
    (text/number/date variable), or a field-filter variable on that exact column."""
    if native_sql(card) is not None:
        for tag in template_tags(card):
            name = tag.get("name")
            if not name:
                continue
            if tag.get("type") == "dimension" and column["id"] in _ints(tag.get("dimension")):
                return ["dimension", ["template-tag", name]]
            if tag.get("type") in TAG_FITS[column["kind"]] and name.lower() == column["name"].lower():
                return ["variable", ["template-tag", name]]
        return None
    if mbql.table_of(card) == column["table_id"]:
        return ["dimension", ["field", column["id"], {"base-type": column["base_type"]}], {"stage-number": 0}]
    return None


def _ints(value: Any) -> list[int]:
    if isinstance(value, list):
        return [x for v in value for x in _ints(v)]
    return [value] if isinstance(value, int) and not isinstance(value, bool) else []


def linkable(dash: JsonDict, column: JsonDict) -> tuple[list[str], list[str]]:
    """(names of charts a filter on this column can reach, names of charts it cannot)."""
    yes: list[str] = []
    no: list[str] = []
    for dc in dash.get("dashcards", []):
        card = dc.get("card") or {}
        if card.get("id"):
            (yes if link_target(card, column) else no).append(card.get("name") or "a chart")
    return yes, no


def new_param(name: str, column: JsonDict, default: Any = None) -> JsonDict:
    ptype, section = PARAM_TYPES[column["kind"]]
    slug = "".join(ch if ch.isalnum() else "_" for ch in name.lower()).strip("_") or "filter"
    p = {"id": uuid.uuid4().hex[:8], "name": name, "slug": slug, "type": ptype, "sectionId": section}
    if default not in (None, "", []):
        p["default"] = default
    return p


def _link_all(dashcards: list[JsonDict], cards: dict[int, JsonDict], param_id: str, column: JsonDict) -> None:
    """Add a mapping for this filter to every card it can reach (cards: dashcard id -> chart)."""
    for dc in dashcards:
        card = cards.get(dc["id"])
        target = link_target(card, column) if card else None
        if card is None or target is None:
            continue
        maps = [pm for pm in dc.get("parameter_mappings") or [] if pm.get("parameter_id") != param_id]
        dc["parameter_mappings"] = maps + [{"parameter_id": param_id, "card_id": card["id"], "target": target}]


# ---------------------------------------------------------------- the edits
def apply_edit(dash: JsonDict, edit: JsonDict, find: Finder) -> JsonDict:
    """The full PUT body (parameters, dashcards, tabs) for `dash` after one edit. Pure: nothing is sent."""
    params = [dict(p) for p in dash.get("parameters") or []]
    tabs = clean_tabs(dash.get("tabs") or [])
    cards = {dc["id"]: dc.get("card") or {} for dc in dash.get("dashcards", [])}
    dashcards = clean_dashcards(dash.get("dashcards", []))
    for dc in dashcards:
        dc["parameter_mappings"] = [dict(pm) for pm in dc.get("parameter_mappings") or []]
    kind = edit["type"]
    if kind == "add_filter":
        if any(p.get("slug") == edit["param"]["slug"] for p in params):
            raise m.MetabaseError(f"The dashboard already has a filter called {edit['param']['name']}.")
        params.append(dict(edit["param"]))
        _link_all(dashcards, cards, edit["param"]["id"], edit["column"])
    elif kind == "connect_filter":
        if not any(p.get("id") == edit["param_id"] for p in params):
            raise m.MetabaseError("That filter is no longer on the dashboard.")
        _link_all(dashcards, cards, edit["param_id"], edit["column"])
    elif kind == "add_tab":
        tabs, dashcards = _add_tab(tabs, dashcards, edit, find)
    elif kind == "add_text":
        dashcards = _add_text(tabs, dashcards, edit)
    elif kind == "remove_filter":
        gone = set(edit["param_ids"])
        missing = gone - {p.get("id") for p in params}
        if missing:
            raise m.MetabaseError("That filter is no longer on the dashboard.")
        params = [p for p in params if p.get("id") not in gone]
        for dc in dashcards:
            dc["parameter_mappings"] = [pm for pm in dc["parameter_mappings"] if pm.get("parameter_id") not in gone]
    elif kind == "rename":
        tabs, params = _rename(tabs, params, edit)
    elif kind == "move_to_tab":
        target = _tab(tabs, edit["tab"])
        found = [find(cid) for cid in edit.get("chart_ids") or []]
        if any(f is None for f in found):
            raise m.MetabaseError("A chart to move is no longer on the dashboard.")
        move_ids = {f["id"] for f in found if f is not None}
        if edit.get("from_tab"):  # everything on that tab, its headings and text too
            source = _tab(tabs, edit["from_tab"])["id"]
            move_ids |= {dc["id"] for dc in dashcards if dc.get("dashboard_tab_id") == source}
        _move_cards(dashcards, move_ids, target["id"])
    elif kind == "remove_tab":
        gone_tab = _tab(tabs, edit["name"])
        rest = [t for t in tabs if t is not gone_tab]
        if not rest:
            raise m.MetabaseError("A dashboard with tabs keeps at least one tab.")
        to = _tab(rest, edit["move_to"]) if edit.get("move_to") else rest[0]
        _move_cards(dashcards, {dc["id"] for dc in dashcards if dc.get("dashboard_tab_id") == gone_tab["id"]}, to["id"])
        tabs = [dict(t, position=i) for i, t in enumerate(rest)]
    else:
        raise ValueError(f"unknown dashboard edit {kind}")
    _check_grid(dashcards)
    return {"parameters": params, "dashcards": dashcards, "tabs": tabs}


def first_tab_name(new_tab: str) -> str:
    """The name for the tab the current charts go on, when a dashboard without tabs gets its first tab."""
    return OTHER_FIRST_TAB if new_tab.strip().lower() == FIRST_TAB.lower() else FIRST_TAB


def _add_tab(
    tabs: list[JsonDict], dashcards: list[JsonDict], edit: JsonDict, find: Finder
) -> tuple[list[JsonDict], list[JsonDict]]:
    if any(t.get("name", "").lower() == edit["name"].lower() for t in tabs):
        raise m.MetabaseError(f"There is already a tab called {edit['name']}.")
    if not tabs:  # Metabase needs every card on a tab once tabs exist: the current cards go on a first tab
        first = edit.get("first_tab") or first_tab_name(
            edit["name"]
        )  # chosen when it was proposed (the preview says it)
        if first.lower() == edit["name"].lower():
            raise m.MetabaseError(f"There is already a tab called {edit['name']}.")
        tabs = [{"id": -1, "name": first, "position": 0}]
        for dc in dashcards:
            dc["dashboard_tab_id"] = -1
    new_id = min([t["id"] for t in tabs if isinstance(t.get("id"), int)] + [0]) - 1
    tabs = tabs + [{"id": new_id, "name": edit["name"], "position": len(tabs)}]
    found = [find(cid) for cid in edit.get("move_chart_ids") or []]
    move_ids = {f["id"] for f in found if f is not None}
    row = 0
    for dc in sorted(dashcards, key=lambda d: (d["row"], d["col"])):
        if dc["id"] in move_ids:
            dc["dashboard_tab_id"], dc["row"], dc["col"] = new_id, row, 0
            row += dc["size_y"]
    return tabs, dashcards


def _tab(tabs: list[JsonDict], name: str) -> JsonDict:
    """A tab by name (ids differ on the preview copy). Fails when it is not there."""
    found = next((t for t in tabs if str(t.get("name", "")).strip().lower() == str(name).strip().lower()), None)
    if found is None:
        raise m.MetabaseError(f"There is no tab called {name} (any more).")
    return found


def _move_cards(dashcards: list[JsonDict], ids: set[Any], tab_id: Any) -> None:
    """Put these cards on a tab, below what is already there, keeping their places relative to each other
    (cards from different tabs one block after another)."""
    bottom = max(
        [dc["row"] + dc["size_y"] for dc in dashcards if dc.get("dashboard_tab_id") == tab_id and dc["id"] not in ids],
        default=0,
    )
    moving = [dc for dc in dashcards if dc["id"] in ids and dc.get("dashboard_tab_id") != tab_id]
    for source in dict.fromkeys(dc.get("dashboard_tab_id") for dc in moving):
        block = [dc for dc in moving if dc.get("dashboard_tab_id") == source]
        top = min(dc["row"] for dc in block)
        for dc in block:
            dc["row"], dc["dashboard_tab_id"] = dc["row"] - top + bottom, tab_id
        bottom = max(dc["row"] + dc["size_y"] for dc in block)


def _rename(tabs: list[JsonDict], params: list[JsonDict], edit: JsonDict) -> tuple[list[JsonDict], list[JsonDict]]:
    """Rename tabs and filters, found by id. Fails if one is gone or two would end up with the same name."""
    lists = {"tab": tabs, "filter": params}
    for r in edit["renames"]:
        items = lists[r["what"]]  # by id on the live dashboard; by the old name on the preview copy (new ids)
        item = next((x for x in items if x.get("id") == r["id"]), None) or next(
            (x for x in items if x.get("name") == r["old"]), None
        )
        if item is None:
            raise m.MetabaseError(f'The {r["what"]} "{r["old"]}" is no longer on the dashboard.')
        item["name"] = r["new"]
    for what, items in lists.items():
        names = [str(x.get("name", "")).lower() for x in items]
        if len(names) != len(set(names)):
            raise m.MetabaseError(f"Two {what}s would have the same name.")
    return tabs, params


def _add_text(tabs: list[JsonDict], dashcards: list[JsonDict], edit: JsonDict) -> list[JsonDict]:
    tab_id = None
    if tabs:
        wanted = (edit.get("tab") or "").lower()
        tab = next((t for t in tabs if t.get("name", "").lower() == wanted), tabs[0])
        tab_id = tab["id"]
    same_tab = [dc for dc in dashcards if dc.get("dashboard_tab_id") == tab_id]
    height = 1 if edit["style"] == "heading" else min(4, 1 + edit["text"].count("\n") + len(edit["text"]) // 120)
    if edit["position"] == "top":
        row = 0
        for dc in same_tab:
            dc["row"] += height
    else:
        row = max([dc["row"] + dc["size_y"] for dc in same_tab], default=0)
    box: JsonDict = {
        "id": -1,
        "card_id": None,
        "row": row,
        "col": 0,
        "size_x": GRID,
        "size_y": height,
        "parameter_mappings": [],
        "visualization_settings": {
            "virtual_card": {
                "name": None,
                "display": edit["style"],
                "visualization_settings": {},
                "dataset_query": {},
                "archived": False,
            },
            "text": edit["text"],
        },
    }
    if tab_id is not None:
        box["dashboard_tab_id"] = tab_id
    return dashcards + [box]


def _check_grid(dashcards: list[JsonDict]) -> None:
    for dc in dashcards:
        if dc["row"] < 0 or dc["col"] < 0 or dc["size_x"] < 1 or dc["size_y"] < 1 or dc["col"] + dc["size_x"] > GRID:
            raise m.MetabaseError("The new layout does not fit the dashboard grid.")


# ---------------------------------------------------------------- noticing other people's edits
def structure(dash: JsonDict) -> JsonDict:
    """Filters (all their settings), tabs, filter links, card places and tabs, and text boxes: if any of these
    changed, a proposal is stale, and Undo would overwrite someone's newer edit."""
    links = sorted(
        [dc.get("id"), pm.get("parameter_id")]
        for dc in dash.get("dashcards", [])
        for pm in dc.get("parameter_mappings") or []
    )
    return {
        "params": sorted(json.dumps(p, sort_keys=True, default=str) for p in dash.get("parameters") or []),
        "tabs": sorted(str(t.get("name")) for t in dash.get("tabs") or []),
        "links": links,
        "cards": signature(dash.get("dashcards", [])),
        # which tab each card is on, and what a heading or text box says: Undo puts these back too
        "card_tabs": sorted([dc.get("id"), str(dc.get("dashboard_tab_id"))] for dc in dash.get("dashcards", [])),
        "texts": sorted(
            [dc.get("id"), json.dumps(dc.get("visualization_settings") or {}, sort_keys=True, default=str)]
            for dc in dash.get("dashcards", [])
            if not dc.get("card_id")
        ),
    }


def matches(p: Proposal) -> bool:
    """True while the dashboard is exactly as our approved change left it (so Undo is safe)."""
    return structure(m.get_dashboard(p["dashboard_id"])) == p["before_state"]["after_sig"]


# ---------------------------------------------------------------- preview / approve / undo
def preview_edit(p: Proposal) -> JsonDict:
    live = m.get_dashboard(p["dashboard_id"])
    if structure(live) != p["old_sig"]:
        raise m.MetabaseError("The dashboard was changed by someone else. Please ask again.")
    apply_edit(live, p["edit"], lambda cid: dashcard_for_chart(live, cid))  # fails here, before any copy is made
    draft = m.copy_dashboard(p["dashboard_id"], f"[Draft] {live.get('name', 'Dashboard')}")
    p["draft_id"] = draft["id"]
    p["draft_deep"] = bool(draft.get("deep_copy"))
    p["draft_cards"] = draft.get("card_ids") or []  # a deep copy's chart copies, deleted with it
    try:
        copy = m.get_dashboard(draft["id"])
        m.update_dashboard(draft["id"], apply_edit(copy, p["edit"], lambda cid: _in_copy(live, copy, cid)))
        m.publish_dashboard(draft["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": draft["id"]}


def approve_edit(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    fresh = m.get_dashboard(p["dashboard_id"])
    if structure(fresh) != p["old_sig"]:
        return {
            "status": "stale",
            "message": "The dashboard was changed by someone else since the proposal. Please ask again.",
        }
    payload = apply_edit(fresh, p["edit"], lambda cid: dashcard_for_chart(fresh, cid))
    p["before_state"] = {
        "parameters": fresh.get("parameters") or [],
        "dashcards": clean_dashcards(fresh.get("dashcards", [])),
        "tabs": clean_tabs(fresh.get("tabs") or []),
    }
    backup_id = backup(f"dashboard_{p['dashboard_id']}", p["before_state"])
    m.update_dashboard(p["dashboard_id"], payload)
    p["before_state"]["after_sig"] = structure(m.get_dashboard(p["dashboard_id"]))
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_id": backup_id}


def undo_edit(p: Proposal) -> JsonDict:
    """Put filters, tabs and cards back. Cards Metabase renumbered (tabs removed) come back as new cards."""
    fresh = m.get_dashboard(p["dashboard_id"])
    current = {dc["id"] for dc in fresh.get("dashcards", [])}
    restored, new_id = [], -1
    for dc in p["before_state"]["dashcards"]:
        dc = dict(dc)
        if dc["id"] not in current:
            dc["id"], new_id = new_id, new_id - 1
        restored.append(dc)
    before_tabs = [dict(t) for t in p["before_state"]["tabs"]]
    now_tabs = clean_tabs(fresh.get("tabs") or [])
    now_ids, new_tab = {t.get("id") for t in now_tabs}, min(
        [0] + [t["id"] for t in now_tabs if isinstance(t.get("id"), int)]
    )
    for t in before_tabs:  # a tab this change removed: Metabase gave its id away, so it is made again
        if t.get("id") not in now_ids:
            new_tab -= 1
            for dc in restored:
                if dc.get("dashboard_tab_id") == t["id"]:
                    dc["dashboard_tab_id"] = new_tab
            t["id"] = new_tab
    if before_tabs and len(now_tabs) > len(before_tabs):
        # Metabase deletes a tab together with the cards on it: move the cards back first, then drop the tab
        m.update_dashboard(p["dashboard_id"], {"dashcards": restored, "tabs": now_tabs})
        restored = clean_dashcards(m.get_dashboard(p["dashboard_id"]).get("dashcards", []))
    m.update_dashboard(
        p["dashboard_id"],
        {"parameters": p["before_state"]["parameters"], "dashcards": restored, "tabs": before_tabs},
    )
    p["status"] = "undone"
    return {"status": "undone"}
