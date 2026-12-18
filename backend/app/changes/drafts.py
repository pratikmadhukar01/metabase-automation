"""Preview copies (drafts): which proposals preview on a copied dashboard, and deleting copies again."""

import logging
import re
from collections.abc import Iterable
from typing import Any

from app.core.types import JsonDict, Proposal
from app.integrations import metabase as m
from app.integrations.shapes import dashcard_for_chart

log = logging.getLogger(__name__)


def no_backup(name: str, state: JsonDict) -> int:
    raise RuntimeError("approve() needs a backup function: nothing is changed without a saved backup")


DASH_KINDS = (
    "filter",
    "layout",
    "duplicate_chart",
    "duplicate_dashboard",
    "dashboard_edit",
    "new_chart",
    "new_dashboard",
    "bundle",
)  # proposals whose preview is a draft copy of the whole dashboard


def _is_dash_draft(p: Proposal) -> bool:
    return p.get("kind") in DASH_KINDS


def _in_copy(live: JsonDict, copy: JsonDict, chart_id: int) -> JsonDict | None:
    """The dashcard in a draft copy that matches a chart on the live dashboard. In a deep copy the charts are new copies
    with new ids, so then the match is by position on the grid."""
    direct = dashcard_for_chart(copy, chart_id)
    if direct is not None:
        return direct
    src = dashcard_for_chart(live, chart_id)
    if src is None:
        return None

    def pos(dash: JsonDict) -> dict[Any, Any]:
        return {t["id"]: t.get("position") for t in dash.get("tabs") or []}

    live_pos, copy_pos = pos(live), pos(copy)
    for dc in copy["dashcards"]:
        if all(dc.get(k) == src.get(k) for k in ("row", "col", "size_x", "size_y")) and copy_pos.get(
            dc.get("dashboard_tab_id")
        ) == live_pos.get(src.get("dashboard_tab_id")):
            return dc
    return None


def _drop_draft_dashboard(p: Proposal, keep: Iterable[int | None] = ()) -> None:
    """Delete the draft dashboard. A deep-copy draft also owns chart copies, which go with it."""
    if not p.get("draft_id"):  # a change applied as part of a bundle has no draft of its own
        return
    try:
        if p.get("draft_deep"):
            m.delete_dashboard_with_cards(p["draft_id"], keep=set(keep), copied=p.get("draft_cards") or [])
        else:
            m.delete_dashboard(p["draft_id"])
    except m.MetabaseError as e:  # a leftover draft is untidy, never a reason to fail: the change itself is done
        log.warning("could not delete preview draft %s: %s", p["draft_id"], e)


def discard_draft(p: Proposal) -> None:
    """Delete whatever preview copies this proposal made (draft dashboard, copied chart, copied dashboard).
    Never raises: it often runs right after a live change was applied, and that change must still be saved (with
    its Undo). A copy that cannot be deleted is logged."""
    with m.as_app():  # the app's own copies: cleaning up never depends on the user's access
        _discard(p)


def _discard(p: Proposal) -> None:
    kind, errors = p.get("kind"), []
    if p.get("draft_id"):
        try:
            if kind in ("duplicate_dashboard", "new_dashboard"):
                m.delete_dashboard_with_cards(p["draft_id"])
            elif _is_dash_draft(p):
                _drop_draft_dashboard(p, keep=[p.get("new_card_id")])
            else:
                m.delete_card(p["draft_id"])
        except m.MetabaseError as e:
            errors.append(e)
        p["draft_id"] = None
    if kind in ("duplicate_chart", "new_chart") and p.get("new_card_id"):
        try:
            m.delete_card(p["new_card_id"])
        except m.MetabaseError as e:
            errors.append(e)
        p["new_card_id"] = None
    for err in errors:
        log.warning("could not delete preview copies of proposal %s: %s", p.get("id"), err)


FOCUS_MAX = 4  # up to this many changed charts preview on their own; more: the whole dashboard
_NEW_CHART = ("new_chart", "duplicate_chart")
_CHART_LEVEL = ("chart", "sql", "query", "format")  # changes to one chart itself


def _alone_ok(dash: JsonDict, card_id: int) -> bool:
    """A chart shown on its own looks as it does on the dashboard: nothing set on its dashboard tile (that would not
    show) and no dashboard filter with a default value on it (the chart alone would show all the data)."""
    dc = dashcard_for_chart(dash, card_id) or next(
        (d for d in dash.get("dashcards") or [] if d.get("card_id") == card_id), None
    )
    if dc is None:
        return False
    if any(v not in (None, "", {}, []) for v in (dc.get("visualization_settings") or {}).values()):
        return False
    defaults = {prm.get("id") for prm in dash.get("parameters") or [] if prm.get("default") not in (None, "", [], {})}
    return not any(pm.get("parameter_id") in defaults for pm in dc.get("parameter_mappings") or [])


def set_focus(p: Proposal, applied: list[Proposal] | None = None) -> None:
    """p["focus"]: the charts a dashboard preview changed, [{name, before, after}] (before None for a new chart), when
    they are few enough to preview on their own, else None (the whole dashboard). Asked by the user: with 20 charts
    they scrolled to find the one that changed. Never for changes to the dashboard itself (layout, tabs, filters,
    headings) or charts that would look different alone."""
    p["focus"] = None
    if not p.get("draft_id") or p.get("kind") not in (*_NEW_CHART, "bundle"):
        return
    changed: list[JsonDict] = []
    if p["kind"] in _NEW_CHART:
        if not p.get("new_card_id"):
            return
        changed.append({"name": p.get("new_title") or p.get("chart_name"), "before": None, "after": p["new_card_id"]})
    else:
        for item, q in zip(p.get("items") or [], applied or []):
            kind = q.get("kind") or "chart"
            if kind in _NEW_CHART and q.get("new_card_id"):
                changed.append(
                    {"name": q.get("new_title") or q.get("chart_name"), "before": None, "after": q["new_card_id"]}
                )
            elif kind in _CHART_LEVEL and q.get("chart_id") and item.get("chart_id"):
                if all(c["after"] != q["chart_id"] for c in changed):
                    changed.append({"name": q.get("chart_name"), "before": item["chart_id"], "after": q["chart_id"]})
            else:  # the dashboard itself changes: show all of it
                return
    if not changed or len(changed) > FOCUS_MAX:
        return
    draft = m.get_dashboard(p["draft_id"])
    live = m.get_dashboard(p["dashboard_id"]) if any(c["before"] for c in changed) else None
    if all(
        _alone_ok(draft, c["after"]) and (c["before"] is None or (live is not None and _alone_ok(live, c["before"])))
        for c in changed
    ):
        for cid in {i for c in changed for i in (c["before"], c["after"]) if i}:
            m.publish("card", cid)  # shown on its own: a chart embed (as chart previews do)
        p["focus"] = changed


def _looks(dash: JsonDict) -> list[tuple[str, list[str]]]:
    """Per tab (in order): its name and what its charts look like, to see which tab a preview changed."""
    import json

    tabs = sorted(dash.get("tabs") or [], key=lambda t: t.get("position") or 0)
    out = []
    for t in tabs:
        cards = []
        for dc in dash.get("dashcards") or []:
            if dc.get("dashboard_tab_id") != t["id"]:
                continue
            c = dc.get("card") or {}
            look = [c.get("name"), c.get("display"), c.get("visualization_settings"), c.get("dataset_query"),
                    dc.get("visualization_settings"), *(dc.get(k) for k in ("row", "col", "size_x", "size_y"))]  # fmt: skip
            # a deep copy's charts have new ids, also inside settings ("sourceId": "card:1193"): not a change
            cards.append(re.sub(r"card:\d+", "card:#", json.dumps(look, sort_keys=True, default=str)))
        out.append((t.get("name") or "", sorted(cards)))
    return out


def open_on_change(p: Proposal) -> str | None:
    """The embed always opens a dashboard on its first tab and cannot be told another (BUG-10: the After showed
    "Overview", where nothing differs). When only later tabs changed, the first changed tab goes first in the preview
    copy. Returns that tab's name, for the preview to say so; the live dashboard's tab order is never touched."""
    if not _is_dash_draft(p) or p.get("kind") in ("duplicate_dashboard", "new_dashboard") or not p.get("draft_id"):
        return None
    draft = m.get_dashboard(p["draft_id"])
    after, before = _looks(draft), _looks(m.get_dashboard(p["dashboard_id"]))
    if len(after) < 2:
        return None
    changed = [i for i, (name, cards) in enumerate(after)
               if i >= len(before) or before[i] != (name, cards)]  # fmt: skip
    if not changed or changed[0] == 0:
        return None
    tabs = sorted(draft["tabs"], key=lambda t: t.get("position") or 0)
    first = tabs.pop(changed[0])
    tabs = [dict(t, position=i) for i, t in enumerate([first, *tabs])]
    from app.changes.layout import build_dashboard_layout_payload

    m.update_dashboard(p["draft_id"], build_dashboard_layout_payload(dict(draft, tabs=tabs), draft["dashcards"]))
    return first.get("name") or "the changed tab"
