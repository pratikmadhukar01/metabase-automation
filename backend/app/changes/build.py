"""Things built from scratch (no SQL, no copying): a new chart on the dashboard ("new_chart") and a whole new
dashboard with its own charts and filters ("new_dashboard"). Charts are query-builder charts made from the simple
description in app/integrations/mbql.py.

new_chart:     preview = the chart is made and test-run, and shown on a draft copy of the dashboard.
               approve = it is added to the live dashboard (undo = the chart-copy undo: remove it, delete the chart).
new_dashboard: preview = the dashboard itself, made in the same collection. approve = it becomes the user's.
"""

from typing import Any

from app.changes.dashboard import _link_all, column_info, new_param
from app.changes.drafts import _drop_draft_dashboard, discard_draft, no_backup
from app.changes.layout import GRID, add_dashcard, build_dashboard_layout_payload, signature
from app.changes.query import catalog
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import mbql
from app.integrations import metabase as m
from app.integrations.shapes import clean_dashcards

GRAPH_DISPLAYS = ("bar", "line", "area", "row", "combo", "scatter", "waterfall")
CHART_W, CHART_H = 12, 6  # two charts per row


def table_fields(database_id: int, table_id: int) -> list[JsonDict]:
    table = next((t for t in m.db_metadata(database_id).get("tables", []) if t.get("id") == table_id), None)
    if table is None:
        raise m.MetabaseError("That table is no longer in the database.")
    return table.get("fields") or []


def viz_for(display: str, spec: JsonDict, color: str | None = None) -> JsonDict:
    """Axis / slice settings so the chart draws the right columns. color: one colour for a one-series chart (a
    remembered preference)."""
    dims, metrics = mbql.result_columns(spec)
    if not (dims and metrics):
        return {}
    if display == "pie":
        return {"pie.dimension": dims[0], "pie.metric": metrics[0]}
    if display in GRAPH_DISPLAYS:
        out: JsonDict = {"graph.dimensions": dims, "graph.metrics": metrics}
        shapes = mbql.series_shapes(spec)
        if shapes and display == "combo":  # each measure drawn as asked (bars + a line)
            out["series_settings"] = {n: {"display": d} for n, d in shapes.items()}
        if color and len(dims) == 1 and len(metrics) == 1 and display != "waterfall":  # one series: one colour
            out.setdefault("series_settings", {}).setdefault(metrics[0], {})["color"] = color
        if spec.get("stacked") and display in ("bar", "area", "row", "combo"):
            out["stackable.stack_type"] = spec["stacked"]
        return out
    return {}


def _sql_viz(display: str, columns: list[str], color: str | None) -> JsonDict:
    """A new SQL chart's axes from its result: the first column along the axis (or the slices), the rest measured."""
    if len(columns) < 2:
        return {}
    if display == "pie":
        return {"pie.dimension": columns[0], "pie.metric": columns[1]}
    if display in GRAPH_DISPLAYS:
        out: JsonDict = {"graph.dimensions": [columns[0]], "graph.metrics": columns[1:]}
        if color and len(columns) == 2 and display != "waterfall":
            out["series_settings"] = {columns[1]: {"color": color}}
        return out
    return {}


def make_sql_card(spec_item: JsonDict, collection_id: int | None) -> tuple[JsonDict, list[str]]:
    """Create a chart from its own SQL ({title, display, database_id, sql}); test-run it. For what the query builder
    cannot do (live: late deliveries compare two dates) on a dashboard with no SQL chart to start from."""
    body = {
        "name": spec_item["title"],
        "display": spec_item["display"],
        "type": "question",
        "dataset_query": {"type": "native", "native": {"query": spec_item["sql"], "template-tags": {}},
                          "database": spec_item["database_id"]},  # fmt: skip
        "visualization_settings": {},
        "collection_id": collection_id,
    }
    card = m.mb("POST", "/api/card", json=body)
    try:
        ran = m.run_card(card["id"])
        viz = _sql_viz(spec_item["display"], ran.get("columns") or [], spec_item.get("color"))
        if viz:
            m.update_card(card["id"], {"visualization_settings": viz})
    except Exception:
        try:
            m.delete_card(card["id"])
        except m.MetabaseError:
            pass
        raise
    return card, ([f'"{spec_item["title"]}" shows no data (its query returns no rows).'] if ran["rows"] == 0 else [])


def make_card(spec_item: JsonDict, collection_id: int | None) -> tuple[JsonDict, list[str]]:
    """Create one chart in Metabase from {title, display, database_id, table_id, query}; test-run it.
    Returns (card, warnings). The caller deletes the card if anything later fails."""
    if spec_item.get("sql"):
        return make_sql_card(spec_item, collection_id)
    fields = table_fields(spec_item["database_id"], spec_item["table_id"])
    lookup = catalog(spec_item["database_id"]) if spec_item["query"].get("joins") else None
    spec = mbql.check(spec_item["query"], fields, lookup)
    body = {
        "name": spec_item["title"],
        "display": spec_item["display"],
        "type": "question",
        "dataset_query": mbql.build(spec, spec_item["table_id"], spec_item["database_id"], fields, lookup),
        "visualization_settings": viz_for(spec_item["display"], spec, spec_item.get("color")),
        "collection_id": collection_id,
    }
    card = m.mb("POST", "/api/card", json=body)
    warnings = []
    try:
        ran = m.run_card(card["id"])
    except Exception:  # the caller never got the card: delete it here, or it stays behind in the collection
        try:
            m.delete_card(card["id"])
        except m.MetabaseError:
            pass
        raise
    if ran["rows"] == 0:
        warnings.append(f'"{spec_item["title"]}" shows no data (its query returns no rows).')
    return card, warnings


def _mappings_for(dash: JsonDict, card: JsonDict, fields: list[JsonDict], table_id: int) -> list[JsonDict]:
    """Connect the dashboard's existing filters to a new chart when the filter's name matches one of its columns."""
    by_name = {f["name"].lower(): f for f in fields}
    holder: list[JsonDict] = [{"id": -1, "parameter_mappings": []}]
    for prm in dash.get("parameters") or []:
        f = by_name.get(str(prm.get("slug") or "").lower()) or by_name.get(str(prm.get("name") or "").lower())
        if f is not None:
            _link_all(holder, {-1: card}, prm["id"], column_info(f, table_id))
    return list(holder[0]["parameter_mappings"])


def _like(dash: JsonDict, card: JsonDict, p: Proposal) -> JsonDict:
    """Where the new chart goes: the bottom of the chosen tab (or the first tab), connected to matching filters."""
    tabs = dash.get("tabs") or []
    tab_id = tabs[0]["id"] if tabs else None
    if p.get("tab_name"):
        wanted = str(p["tab_name"]).lower()
        tab = next((t for t in tabs if str(t.get("name", "")).lower() == wanted), None)
        if tab is None:
            raise m.MetabaseError(
                f'There is no tab called "{p["tab_name"]}". Add the tab first (it can be in the same message).'
            )
        tab_id = tab["id"]
    fields = table_fields(p["database_id"], p["table_id"]) if p.get("table_id") else []
    return {
        "dashboard_tab_id": tab_id,
        "size_x": int((p.get("look") or {}).get("size_x") or CHART_W),  # remembered size, or the dashboard's own
        "size_y": int((p.get("look") or {}).get("size_y") or CHART_H),
        "parameter_mappings": _mappings_for(dash, card, fields, p["table_id"]) if fields else [],  # SQL: none
        "at_top": p.get("position") == "top",
    }


# ---------------------------------------------------------------- a new chart on this dashboard
def prepare_new_chart(p: Proposal, live: JsonDict) -> JsonDict:
    """Make the new chart and test-run it. Sets p["new_card_id"]; the caller deletes it if anything later fails."""
    card, p["warnings"] = make_card(
        {k: p.get(k) for k in ("database_id", "table_id")}
        | {
            "title": p["new_title"],
            "display": p["new_display"],
            "query": p.get("new_query"),
            "sql": p.get("new_sql"),
            "color": (p.get("look") or {}).get("color"),
        },
        live.get("collection_id"),
    )
    p["new_card_id"] = card["id"]
    return card


def preview_new_chart(p: Proposal) -> JsonDict:
    live = m.get_dashboard(p["dashboard_id"])
    card = prepare_new_chart(p, live)
    try:
        draft = m.copy_dashboard(p["dashboard_id"], f"[Draft] {live.get('name', 'Dashboard')}")
        p["draft_id"] = draft["id"]
        p["draft_deep"] = bool(draft.get("deep_copy"))
        p["draft_cards"] = draft.get("card_ids") or []  # a deep copy's chart copies, deleted with it
        copy = m.get_dashboard(draft["id"])
        added = add_dashcard(copy["dashcards"], card["id"], like=_like(copy, card, p))
        m.update_dashboard(draft["id"], build_dashboard_layout_payload(copy, added))
        m.publish_dashboard(draft["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": p["draft_id"]}


def approve_new_chart(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    fresh = m.get_dashboard(p["dashboard_id"])
    if signature(fresh["dashcards"]) != p["old_sig"]:
        return {
            "status": "stale",
            "message": "The dashboard was changed by someone else since the proposal. Please ask again.",
        }
    card = m.get_card(p["new_card_id"])
    payload = build_dashboard_layout_payload(
        fresh, add_dashcard(fresh["dashcards"], card["id"], like=_like(fresh, card, p))
    )
    p["before_state"] = {"dashcards": clean_dashcards(fresh["dashcards"]), "new_card_id": p["new_card_id"]}
    backup_id = backup(f"new_chart_{p['dashboard_id']}", p["before_state"])
    m.update_dashboard(p["dashboard_id"], payload)
    p["before_state"]["after_sig"] = signature(m.get_dashboard(p["dashboard_id"])["dashcards"])
    _drop_draft_dashboard(p, keep=[p["new_card_id"]])  # the chart stays: it is on the live dashboard now
    p["draft_id"] = None
    p["status"] = "applied"
    return {"status": "applied", "backup_id": backup_id}


# ---------------------------------------------------------------- a whole new dashboard
def preview_new_dashboard(p: Proposal) -> JsonDict:
    live = m.get_dashboard(p["dashboard_id"])
    collection_id = p.get("collection_id") or live.get("collection_id")
    made: list[int] = []
    try:
        dash = m.mb("POST", "/api/dashboard", json={"name": p["new_title"], "collection_id": collection_id})
        p["draft_id"] = p["new_dashboard_id"] = dash["id"]
        dashcards: list[JsonDict] = []
        cards: dict[int, JsonDict] = {}
        warnings: list[str] = []
        charts = p.get("new_charts") or []
        names = [str(t) for t in p.get("new_tabs") or []]  # BUG-46: a new dashboard may have tabs
        tabs = [{"id": -(200 + i), "name": n, "position": i} for i, n in enumerate(names)]
        tab_of = {n.lower(): t["id"] for n, t in zip(names, tabs)}
        groups: dict[Any, list[JsonDict]] = {}
        for item in charts:  # each tab's charts in the order given; no tab named = the first tab
            groups.setdefault(
                tab_of.get(str(item.get("tab") or "").lower(), tabs[0]["id"] if tabs else None), []
            ).append(item)
        n = 0
        for tab_id, items in groups.items():
            row = 0
            if p.get("heading") and (tab_id is None or tab_id == tabs[0]["id"]):
                dashcards.append(dict(_heading(p["heading"], -100), **({"dashboard_tab_id": tab_id} if tabs else {})))
                row = 1
            look = p.get("look") or {}  # the user's habits (a new dashboard has no rules or pattern of its own)
            per_row, tall = int(look.get("per_row") or 2), int(look.get("size_y") or CHART_H)
            for i, item in enumerate(items):
                card, w = make_card(
                    dict(item, color=(look.get("colors") or {}).get(item.get("display"))), collection_id
                )
                made.append(card["id"])
                warnings += w
                in_row = min(per_row, len(items) - (i // per_row) * per_row)  # the last row shares the full width
                width = GRID // in_row
                n += 1
                dc_id = -n
                dc = {"id": dc_id, "card_id": card["id"], "row": row + (i // per_row) * tall,
                      "col": (i % per_row) * width, "size_x": width, "size_y": tall, "parameter_mappings": [],
                      "visualization_settings": {}}  # fmt: skip
                if tabs:
                    dc["dashboard_tab_id"] = tab_id
                dashcards.append(dc)
                cards[dc_id] = card
        params = []
        for f in p.get("new_filters") or []:
            col = f["column"]
            prm = new_param(f["name"], col)
            params.append(prm)
            _link_all(dashcards, cards, prm["id"], col)
        m.update_dashboard(
            dash["id"], {"dashcards": dashcards, "parameters": params} | ({"tabs": tabs} if tabs else {})
        )
        m.publish_dashboard(dash["id"])
        p["warnings"] = warnings
    except Exception:
        for cid in made:
            try:
                m.delete_card(cid)
            except m.MetabaseError:
                pass
        if p.get("draft_id"):
            try:
                m.delete_dashboard(p["draft_id"])
            except m.MetabaseError:
                pass
            p["draft_id"] = p["new_dashboard_id"] = None
        raise
    return {"draft_id": p["draft_id"]}


def _heading(text: str, dc_id: int) -> JsonDict:
    return {
        "id": dc_id,
        "card_id": None,
        "row": 0,
        "col": 0,
        "size_x": GRID,
        "size_y": 1,
        "parameter_mappings": [],
        "visualization_settings": {
            "virtual_card": {
                "name": None,
                "display": "heading",
                "visualization_settings": {},
                "dataset_query": {},
                "archived": False,
            },
            "text": text,
        },
    }


def approve_new_dashboard(p: Proposal, backup: Any = None) -> JsonDict:
    """Nothing live changes: the previewed dashboard simply stays and becomes the user's (done by the service)."""
    p["before_state"] = {"new_dashboard_id": p["new_dashboard_id"]}
    p["draft_id"] = None
    p["status"] = "applied"
    return {"status": "applied", "new_dashboard_id": p["new_dashboard_id"]}
