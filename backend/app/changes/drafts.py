"""Preview copies (drafts): which proposals preview on a copied dashboard, and deleting copies again."""

import logging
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
