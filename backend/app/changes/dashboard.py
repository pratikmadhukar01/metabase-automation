"""Changes to the dashboard itself (kind "dashboard_edit"): add a filter, connect a filter to charts, add a tab,
move charts to another tab or show them there as well (keep: the same chart on both tabs), remove a tab (its
charts move first), add, change or remove a heading or text box,
change a filter's settings (several values or one, and its type: "is", "contains", "between" ...).
Preview on a draft copy -> approve (backup first) -> undo.

Every change is a small description in p["edit"]; apply_edit() turns it into the dashboard Metabase should save. The
same function runs on the draft copy (preview) and on the live dashboard (approve), so both always match.
"""

import json
import re
import uuid
from collections.abc import Callable
from typing import Any

from app.changes.drafts import _in_copy, discard_draft, no_backup
from app.changes.layout import GRID, card_keys, signature, signature_by_id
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
    "edit_text",
    "remove_text",
    "filter_settings",
)  # every kind of dashboard edit
FIRST_TAB = "Overview"  # name of the first tab when a dashboard without tabs gets its first extra tab
OTHER_FIRST_TAB = "Main"  # ... when the new tab itself is called "Overview": two tabs never share a name
PARAM_TYPES = {"text": ("string/=", "string"), "number": ("number/=", "number"), "date": ("date/all-options", "date")}
TAG_FITS = {"text": ("text",), "number": ("number",), "date": ("date",)}  # SQL variable types per filter kind

Finder = Callable[[int], JsonDict | None]  # chart id -> its dashcard on the dashboard being changed

TEXT_STYLES = ("heading", "text")  # the kinds of text card the assistant reads and changes (not links or iframes)
# the types a filter can have, by its kind (the kind comes from its column, so it never changes): name -> Metabase type
FILTER_TYPES = {
    "text": {
        "is": "string/=", "is not": "string/!=", "contains": "string/contains",
        "does not contain": "string/does-not-contain", "starts with": "string/starts-with", "ends with": "string/ends-with",
    },
    "number": {
        "equal to": "number/=", "not equal to": "number/!=", "between": "number/between",
        "at least": "number/>=", "at most": "number/<=",
    },
    "date": {
        "all options": "date/all-options", "single date": "date/single", "date range": "date/range",
        "relative date": "date/relative", "month and year": "date/month-year", "quarter and year": "date/quarter-year",
    },
}  # fmt: skip
MULTI_TYPES = {"string/=", "string/!=", "number/=", "number/!=", "category", "id"}  # can take several values
_DATE_SHAPES = {  # what a date filter's default looks like for each date type
    "date/single": r"\d{4}-\d{2}-\d{2}",
    "date/range": r"\d{4}-\d{2}-\d{2}~\d{4}-\d{2}-\d{2}",
    "date/month-year": r"\d{4}-\d{2}",
    "date/quarter-year": r"Q[1-4]-\d{4}",
    "date/relative": r"(past|next|last|this)\w*",
}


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


Links = dict[int, dict[int, list[JsonDict]]]  # database id -> table id -> its columns (read once per call)


def _columns_of(card: JsonDict, links: Links) -> dict[int, list[JsonDict]]:
    db = card.get("database_id")
    if not isinstance(db, int):
        return {}
    if db not in links:
        try:
            links[db] = {t["id"]: t.get("fields") or [] for t in m.db_metadata(db).get("tables", []) if "id" in t}
        except m.MetabaseError:
            links[db] = {}
    return links[db]


def link_target(card: JsonDict, column: JsonDict, links: Links | None = None) -> list[Any] | None:
    """How a filter on this column reaches this chart, or None if it cannot.
    Query-builder chart on the same table: the column itself; on a table it joins: the joined column; on a table that
    links to the column's table (customer_id -> customers): the column through that link, as Metabase does it
    (BUG-37: a filter "on all charts" reached 3 of 13). SQL chart: a {{variable}} with the column's name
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
    table = mbql.table_of(card)
    if table is None:
        return None
    if table == column["table_id"]:
        return ["dimension", ["field", column["id"], {"base-type": column["base_type"]}], {"stage-number": 0}]
    stage = (card.get("dataset_query") or {}).get("stages", [{}])[0]
    for j in stage.get("joins") or []:  # a table the chart joins
        if ((j.get("stages") or [{}])[0]).get("source-table") == column["table_id"] and j.get("alias"):
            return ["dimension", ["field", column["id"], {"base-type": column["base_type"], "join-alias": j["alias"]}],
                    {"stage-number": 0}]  # fmt: skip
    if links is None:
        return None
    tables = _columns_of(card, links)
    theirs = {f.get("id") for f in tables.get(column["table_id"], [])}
    via = next((f for f in tables.get(table, []) if f.get("fk_target_field_id") in theirs and f.get("id")), None)
    if via is None:
        return None
    return ["dimension", ["field", column["id"], {"base-type": column["base_type"], "source-field": via["id"]}],
            {"stage-number": 0}]  # fmt: skip


def why_not(card: JsonDict, column: JsonDict) -> str:
    """Why a filter on this column cannot reach this chart, in the user's words."""
    if native_sql(card) is not None:
        return f"a SQL chart without a {{{{{column['name']}}}}} variable"
    if mbql.table_of(card) is None:
        return "built on another saved question"
    return "its data has no link to the column's table"


def _ints(value: Any) -> list[int]:
    if isinstance(value, list):
        return [x for v in value for x in _ints(v)]
    return [value] if isinstance(value, int) and not isinstance(value, bool) else []


def filter_column(dash: JsonDict, param_id: Any, links: Links | None = None) -> JsonDict | None:
    """The column a dashboard filter uses, read from a chart it is connected to (None when no chart uses it, or it
    only feeds SQL variables)."""
    links = {} if links is None else links
    for dc in dash.get("dashcards", []):
        card = dc.get("card") or {}
        for pm in dc.get("parameter_mappings") or []:
            if pm.get("parameter_id") != param_id:
                continue
            target = pm.get("target") or []
            ref = target[1] if len(target) > 1 and isinstance(target[1], list) else []
            if len(ref) < 2 or ref[0] != "field" or not isinstance(ref[1], int):
                continue
            for table_id, fields in _columns_of(card, links).items():
                field = next((f for f in fields if f.get("id") == ref[1]), None)
                if field is not None:
                    return column_info(field, table_id)
    return None


def linkable(dash: JsonDict, column: JsonDict, why: bool = False) -> tuple[list[str], list[str]]:
    """(names of charts a filter on this column can reach, names of charts it cannot; with why=True each with its
    reason, "Top sellers (a SQL chart without a {{state}} variable)")."""
    yes: list[str] = []
    no: list[str] = []
    links: Links = {}
    for dc in dash.get("dashcards", []):
        card = dc.get("card") or {}
        if card.get("id"):
            name = card.get("name") or "a chart"
            if link_target(card, column, links):
                yes.append(name)
            else:
                no.append(f"{name} ({why_not(card, column)})" if why else name)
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
    links: Links = {}
    for dc in dashcards:
        card = cards.get(dc["id"])
        target = link_target(card, column, links) if card else None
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
        if edit.get("keep"):  # the same charts shown there as well: nothing leaves its tab
            move_ids = _copy_cards(dashcards, move_ids, target["id"])
        sources = {dc.get("dashboard_tab_id") for dc in dashcards if dc["id"] in move_ids}
        _move_cards(dashcards, move_ids, target["id"])
        if not edit.get("keep"):
            for tab_id in sources:  # the charts left behind close up the gaps
                settle(dashcards, tab_id)
    elif kind == "edit_text":
        box = _text_box(tabs, dashcards, edit)
        settings = json.loads(json.dumps(box.get("visualization_settings") or {}))
        settings["text"] = edit["text"]
        if edit.get("style"):
            settings.setdefault("virtual_card", {})["display"] = edit["style"]
        box["visualization_settings"] = settings
    elif kind == "remove_text":
        for gone in edit["boxes"]:
            box = _text_box(tabs, dashcards, gone)
            dashcards = [dc for dc in dashcards if dc is not box]
            _close_gap(dashcards, box)
    elif kind == "filter_settings":
        prm = next((x for x in params if x.get("id") == edit["param_id"]), None) or next(
            (x for x in params if x.get("name") == edit["name"]), None
        )
        if prm is None:
            raise m.MetabaseError(f'The filter "{edit["name"]}" is no longer on the dashboard.')
        params[params.index(prm)] = filter_with(prm, edit.get("filter_type"), edit.get("multi"))
    elif kind == "reorder_tabs":
        order = [_tab(tabs, name) for name in edit["order"]]
        if len({id(t) for t in order}) != len(tabs):
            raise m.MetabaseError("The tabs changed meanwhile: name every tab once.")
        tabs = [dict(t, position=i) for i, t in enumerate(order)]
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
    if any(f is None for f in found):
        raise m.MetabaseError("A chart for the new tab is no longer on the dashboard.")
    move_ids = {f["id"] for f in found if f is not None}
    if edit.get("keep"):  # the same charts shown on the new tab as well, laid out as they are now
        _move_cards(dashcards, _copy_cards(dashcards, move_ids, new_id), new_id)
        return tabs, dashcards
    # live (dashboard 717): the moved charts were stacked one under another at the left, half width; they keep
    # their places and sizes relative to each other, and both tabs close the gaps left behind
    sources = {dc.get("dashboard_tab_id") for dc in dashcards if dc["id"] in move_ids}
    _move_cards(dashcards, move_ids, new_id)
    for tab_id in sources | {new_id}:
        settle(dashcards, tab_id)
    return tabs, dashcards


def settle(dashcards: list[JsonDict], tab_id: Any) -> None:
    """Close the empty rows on a tab: each card goes up as far as it can, in its own columns, in reading order
    (side-by-side cards stay side by side; nothing changes size or column)."""
    on_tab = sorted(
        (dc for dc in dashcards if dc.get("dashboard_tab_id") == tab_id), key=lambda d: (d["row"], d["col"])
    )
    placed: list[JsonDict] = []
    for dc in on_tab:
        left, right = dc["col"], dc["col"] + dc["size_x"]
        dc["row"] = max(
            [p["row"] + p["size_y"] for p in placed if p["col"] < right and left < p["col"] + p["size_x"]], default=0
        )
        placed.append(dc)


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


def _copy_cards(dashcards: list[JsonDict], ids: set[Any], tab_id: Any) -> set[Any]:
    """Add a second tile for each of these cards (same chart, same size, look and filter connections), not yet
    placed: _move_cards puts them on the tab. The originals stay where they are. Returns the new tiles' ids."""
    next_id = min([dc["id"] for dc in dashcards if isinstance(dc.get("id"), int)] + [0]) - 1
    new_ids: set[Any] = set()
    for dc in sorted((d for d in dashcards if d["id"] in ids and d.get("dashboard_tab_id") != tab_id),
                     key=lambda d: (d["row"], d["col"])):  # fmt: skip
        copy = json.loads(json.dumps(dc))
        copy["id"], next_id = next_id, next_id - 1
        dashcards.append(copy)
        new_ids.add(copy["id"])
    return new_ids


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


# ---------------------------------------------------------------- headings and text boxes
def text_style(dc: JsonDict) -> str | None:
    """heading or text for a heading or text box; None for charts, links and anything else."""
    if dc.get("card_id"):
        return None
    style = ((dc.get("visualization_settings") or {}).get("virtual_card") or {}).get("display")
    return style if style in TEXT_STYLES else None


def text_boxes(dash: JsonDict) -> list[JsonDict]:
    """The dashboard's headings and text boxes, top to bottom: {id, style, text, tab, row, col}."""
    names = {t.get("id"): t.get("name") for t in dash.get("tabs") or []}
    out = [
        {
            "id": dc.get("id"),
            "style": text_style(dc),
            "text": str((dc.get("visualization_settings") or {}).get("text") or ""),
            "tab": names.get(dc.get("dashboard_tab_id")),
            "row": dc.get("row"),
            "col": dc.get("col"),
        }
        for dc in dash.get("dashcards", [])
        if text_style(dc)
    ]
    tab_order = {t.get("name"): t.get("position") or 0 for t in dash.get("tabs") or []}
    return sorted(out, key=lambda b: (tab_order.get(b["tab"], 0), b["row"] or 0, b["col"] or 0))


def _text_box(tabs: list[JsonDict], dashcards: list[JsonDict], want: JsonDict) -> JsonDict:
    """The heading or text box a change is about: by id on the live dashboard; on the preview copy (new ids) the one
    with the same text, place and tab. Fails when it was changed or removed since."""
    names = {t.get("id"): t.get("name") for t in tabs}

    def same(dc: JsonDict) -> bool:
        return (
            bool(text_style(dc)) and str((dc.get("visualization_settings") or {}).get("text") or "") == want["old_text"]
        )

    found = next((dc for dc in dashcards if dc.get("id") == want["dashcard_id"] and same(dc)), None) or next(
        (
            dc
            for dc in dashcards
            if same(dc)
            and (dc.get("row"), dc.get("col")) == (want["row"], want["col"])
            and names.get(dc.get("dashboard_tab_id")) == want.get("tab")
        ),
        None,
    )
    if found is None:
        raise m.MetabaseError("That heading or text box was changed or removed since. Please ask again.")
    return found


def _close_gap(dashcards: list[JsonDict], gone: JsonDict) -> None:
    """After a heading or text box is removed: when nothing else is on its rows, the cards below move up."""
    tab, top, height = gone.get("dashboard_tab_id"), gone["row"], gone["size_y"]
    same_tab = [dc for dc in dashcards if dc.get("dashboard_tab_id") == tab]
    if any(dc["row"] < top + height and dc["row"] + dc["size_y"] > top for dc in same_tab):
        return  # something sits beside it: moving the rest up would overlap
    for dc in same_tab:
        if dc["row"] >= top + height:
            dc["row"] -= height


# ---------------------------------------------------------------- filter settings
def filter_kind(prm: JsonDict) -> str | None:
    """text, number or date: what the filter's column holds (never changes). None for other filters."""
    t = str(prm.get("type") or "")
    if t.startswith(("string/", "location/")) or t in ("category", "id"):
        return "text"
    if t.startswith("number/"):
        return "number"
    if t.startswith("date/"):
        return "date"
    return None


def type_name(prm_type: str | None) -> str:
    """A filter type in words ("contains"); the raw type when it is not one we know."""
    for kinds in FILTER_TYPES.values():
        for name, t in kinds.items():
            if t == prm_type:
                return name
    return {"category": "is", "id": "is"}.get(str(prm_type), str(prm_type))


def several_values(prm: JsonDict) -> bool | None:
    """True when people can pick several values, False for one; None when the type cannot take several."""
    if prm.get("type") not in MULTI_TYPES:
        return None
    return prm.get("isMultiSelect") is not False  # Metabase's default is several


def _fit_default(prm_type: str, multi: bool | None, default: Any) -> Any:
    """The default value kept after a settings change: cut to one value when only one is allowed, and cleared when
    its shape does not fit the new type (a 'past 30 days' default on a single-date filter)."""
    if default in (None, "", []):
        return None
    if prm_type.startswith("date/"):
        shape = _DATE_SHAPES.get(prm_type)
        if shape is None:  # all options: any date value
            return default
        return default if isinstance(default, str) and re.fullmatch(shape, default) else None
    values = default if isinstance(default, list) else [default]
    if prm_type == "number/between":
        return values if len(values) == 2 else None
    if prm_type not in MULTI_TYPES or multi is False:
        return values[:1]
    return values


def filter_with(prm: JsonDict, new_type: str | None, multi: bool | None) -> JsonDict:
    """A filter after a settings change: its type and whether it takes several values; its default fitted."""
    out = dict(prm)
    if new_type:
        out["type"] = new_type
    if out.get("type") not in MULTI_TYPES:
        out.pop("isMultiSelect", None)
    elif multi is not None:
        out["isMultiSelect"] = bool(multi)
    fitted = _fit_default(str(out.get("type")), several_values(out), out.get("default"))
    if fitted is None:
        out.pop("default", None)
    else:
        out["default"] = fitted
    return out


def filter_links(dash: JsonDict, prm: JsonDict) -> tuple[list[str], list[str]]:
    """(charts whose SQL gets this filter's value, charts where it fills a plain SQL variable like {{city}}).
    The SQL decides how such a filter matches; a plain variable also takes one value only (Metabase refuses several)."""
    links = [
        (str((dc.get("card") or {}).get("name")), pm.get("target") or [None])
        for dc in dash.get("dashcards", [])
        for pm in dc.get("parameter_mappings") or []
        if pm.get("parameter_id") == prm.get("id")
    ]
    on_sql = sorted({n for n, t in links if "template-tag" in json.dumps(t)})
    return on_sql, sorted({n for n, t in links if t[0] == "variable"})


def picks_several(dash: JsonDict, prm: JsonDict) -> bool | None:
    """Whether people can really pick several values: never when the filter fills a plain SQL variable."""
    multi = several_values(prm)
    return False if multi and filter_links(dash, prm)[1] else multi


def _check_grid(dashcards: list[JsonDict]) -> None:
    for dc in dashcards:
        if dc["row"] < 0 or dc["col"] < 0 or dc["size_x"] < 1 or dc["size_y"] < 1 or dc["col"] + dc["size_x"] > GRID:
            raise m.MetabaseError("The new layout does not fit the dashboard grid.")


# ---------------------------------------------------------------- noticing other people's edits
def structure(dash: JsonDict) -> JsonDict:
    """Filters (all their settings), tabs, filter links, card places and tabs, and text boxes: if any of these
    changed, a proposal is stale, and Undo would overwrite someone's newer edit. Cards are known by what they show
    and tabs by name, not by Metabase's ids, which change when an Undo re-adds them (BUG-53)."""
    cards = dash.get("dashcards", [])
    key = card_keys(cards)
    tab = {t.get("id"): str(t.get("name")) for t in dash.get("tabs") or []}
    return {
        "params": sorted(json.dumps(p, sort_keys=True, default=str) for p in dash.get("parameters") or []),
        "tabs": sorted(tab.values()),
        "links": sorted([key[dc.get("id")], str(pm.get("parameter_id")), json.dumps(pm.get("target"), default=str)]
                        for dc in cards for pm in dc.get("parameter_mappings") or []),  # fmt: skip
        "cards": signature(cards),
        "card_tabs": sorted([key[dc.get("id")], tab.get(dc.get("dashboard_tab_id"), "")] for dc in cards),
    }


def structure_by_id(dash: JsonDict) -> JsonDict:
    """The old form, by Metabase's ids, still stored on changes approved before BUG-53 was fixed."""
    links = sorted(
        [dc.get("id"), pm.get("parameter_id")]
        for dc in dash.get("dashcards", [])
        for pm in dc.get("parameter_mappings") or []
    )
    return {
        "params": sorted(json.dumps(p, sort_keys=True, default=str) for p in dash.get("parameters") or []),
        "tabs": sorted(str(t.get("name")) for t in dash.get("tabs") or []),
        "links": links,
        "cards": signature_by_id(dash.get("dashcards", [])),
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
    live = m.get_dashboard(p["dashboard_id"])
    return p["before_state"]["after_sig"] in (structure(live), structure_by_id(live))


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
