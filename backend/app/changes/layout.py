"""Dashboard layout on the 24-column grid: the grid rules, and preview -> approve -> undo."""

import json
from typing import Any

from app.changes.drafts import _in_copy, discard_draft, no_backup
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import metabase as m
from app.integrations.shapes import clean_dashcards, clean_tabs, dashcard_for_chart

GRID = 24  # Metabase dashboards are 24 columns wide


LAYOUT_ACTIONS = (
    "move_to_top",
    "move_up",
    "move_down",
    "move_left",
    "move_right",
    "wider",
    "narrower",
    "taller",
    "shorter",
    "full_width",
    "set_size",
    "remove",
    "place_beside",  # next to another chart, which stays where it is
    "move_to_row",  # into the Nth row of charts ("on the second row")
    "close_gap",  # its row (or row N of its tab) closes up from the left: no empty space, order and sizes kept
)
WIDTHS = {"full": GRID, "half": GRID // 2, "third": GRID // 3, "two_thirds": GRID * 2 // 3,
          "quarter": GRID // 4, "three_quarters": GRID * 3 // 4}  # fmt: skip
ARRANGE = "arrange"  # the whole dashboard (or some tabs) at once: same size for every chart, N per row
MAX_PER_ROW = 4  # 24 columns: 1, 2, 3 or 4 charts per row (24, 12, 8 or 6 columns each)


class LayoutValidationError(ValueError):
    """Raised when a dashboard layout payload has invalid tab references or card geometry."""


def validate_dashboard_payload(dash: JsonDict, payload: JsonDict) -> None:
    """Validate that every card and tab in `payload` is valid for `dash` before calling Metabase."""
    dashboard_id = dash.get("id")
    existing_tabs = dash.get("tabs") or []
    valid_tab_ids = {t["id"] for t in existing_tabs if t.get("id") is not None}

    if "tabs" in payload:
        payload_tabs = payload.get("tabs")
        if payload_tabs is None or not isinstance(payload_tabs, list):
            raise LayoutValidationError(f"Dashboard {dashboard_id} tabs payload must be a list.")
        if not existing_tabs and payload_tabs:
            raise LayoutValidationError(
                f"Dashboard {dashboard_id} has no tabs; cannot send non-empty tabs without creating them first."
            )
        for tab in payload_tabs:
            tid = tab.get("id")
            if tid is None or tid not in valid_tab_ids:
                raise LayoutValidationError(
                    f"Tab {tid} does not belong to dashboard {dashboard_id} (valid tab IDs: {sorted(valid_tab_ids)})."
                )
    elif existing_tabs:
        raise LayoutValidationError(
            f"Dashboard {dashboard_id} has existing tabs {sorted(valid_tab_ids)}; payload must include 'tabs'."
        )

    for dc in payload.get("dashcards", []):
        card_label = dc.get("card_id") if dc.get("card_id") is not None else dc.get("id")
        tab_id = dc.get("dashboard_tab_id")
        if not existing_tabs:
            if tab_id is not None:
                raise LayoutValidationError(
                    f"Card {card_label} references dashboard_tab_id={tab_id}, but dashboard {dashboard_id} has no tabs."
                )
        else:
            if tab_id is None or tab_id not in valid_tab_ids:
                raise LayoutValidationError(
                    f"Card {card_label} references invalid dashboard_tab_id={tab_id} for dashboard {dashboard_id} "
                    f"(valid tab IDs: {sorted(valid_tab_ids)})."
                )
        if dc.get("row", 0) < 0 or dc.get("col", 0) < 0 or dc.get("size_x", 0) < 1 or dc.get("size_y", 0) < 1:
            raise LayoutValidationError(f"Card {card_label} has invalid grid dimensions or position.")
        if dc["col"] + dc["size_x"] > GRID:
            raise LayoutValidationError(f"Card {card_label} exceeds the {GRID}-column grid width.")


def build_dashboard_layout_payload(dash: JsonDict, dashcards: list[JsonDict]) -> JsonDict:
    """Build and validate a complete PUT /api/dashboard/{id} layout payload preserving tabs and card settings."""
    payload = {
        "dashcards": clean_dashcards(dashcards),
        "tabs": clean_tabs(dash.get("tabs") or []),
    }
    validate_dashboard_payload(dash, payload)
    return payload


def card_keys(dashcards: list[JsonDict]) -> dict[Any, str]:
    """A name for each card on the dashboard that survives Metabase giving it a new id. Undo of a tab change or a
    removal re-adds cards with new ids, and then the older change's Undo was refused as if someone had edited the
    dashboard (BUG-53). A chart is known by its chart id (and which copy of it), a text box by what it says."""
    keys: dict[Any, str] = {}
    seen: dict[str, int] = {}
    for dc in sorted(dashcards, key=lambda d: (d.get("row") or 0, d.get("col") or 0, str(d.get("id")))):
        base = (f"chart {dc['card_id']}" if dc.get("card_id") else
                "text " + json.dumps((dc.get("visualization_settings") or {}).get("text"), default=str))  # fmt: skip
        seen[base] = seen.get(base, 0) + 1
        keys[dc.get("id")] = base if seen[base] == 1 else f"{base} #{seen[base]}"
    return keys


def signature(dashcards: list[JsonDict]) -> list[list[Any]]:
    """Where every card sits. Used to notice that somebody else rearranged the dashboard."""
    keys = card_keys(dashcards)
    return sorted([keys[dc.get("id")], dc["row"], dc["col"], dc["size_x"], dc["size_y"]] for dc in dashcards)


def signature_by_id(dashcards: list[JsonDict]) -> list[list[Any]]:
    """The old form (by Metabase's card ids), still stored on changes approved before BUG-53 was fixed."""
    return sorted([dc.get("id"), dc["row"], dc["col"], dc["size_x"], dc["size_y"]] for dc in dashcards)


def overlaps(a: JsonDict, b: JsonDict) -> bool:
    return (
        a["col"] < b["col"] + b["size_x"]
        and b["col"] < a["col"] + a["size_x"]
        and a["row"] < b["row"] + b["size_y"]
        and b["row"] < a["row"] + a["size_y"]
    )


def chart_rows(cards: list[JsonDict]) -> list[list[JsonDict]]:
    """The rows of a tab as a reader sees them: cards whose rows overlap form one row, top to bottom."""
    rows: list[list[JsonDict]] = []
    end = -1
    for c in sorted(cards, key=lambda d: (d["row"], d["col"])):
        if rows and c["row"] < end:
            rows[-1].append(c)
            end = max(end, c["row"] + c["size_y"])
        else:
            rows.append([c])
            end = c["row"] + c["size_y"]
    return rows


def _free_run(band: list[JsonDict], start: int) -> int:
    """Free columns from `start` to the right in a row of cards."""
    stop = min([c["col"] for c in band if c["col"] >= start] + [GRID])
    return 0 if any(c["col"] < start < c["col"] + c["size_x"] for c in band) else stop - start


def _close_gap(others: list[JsonDict], old: JsonDict) -> None:
    """The place a moved card left: when its row is now empty, the cards below move up into it."""
    band = [o for o in others if o["row"] < old["row"] + old["size_y"] and old["row"] < o["row"] + o["size_y"]]
    if band:
        return
    below = [o for o in others if o["row"] >= old["row"] + old["size_y"]]
    for o in below:
        o["row"] -= old["size_y"]


def _beside(t: JsonDict, anchor: JsonDict, others: list[JsonDict]) -> None:
    """Put t next to `anchor`, which keeps its place: in the free columns to its right (or left), else the anchor
    gives up half its width. t takes the anchor's row and height."""
    band = [o for o in others if o is not anchor and o["row"] < anchor["row"] + anchor["size_y"]
            and anchor["row"] < o["row"] + o["size_y"]]  # fmt: skip
    right = _free_run(band, anchor["col"] + anchor["size_x"])
    left_free = anchor["col"] - max(
        [o["col"] + o["size_x"] for o in band if o["col"] + o["size_x"] <= anchor["col"]] + [0]
    )
    t["row"], t["size_y"] = anchor["row"], anchor["size_y"]
    if right >= 2:
        t["col"], t["size_x"] = anchor["col"] + anchor["size_x"], min(t["size_x"], right)
    elif left_free >= 2:
        t["size_x"] = min(t["size_x"], left_free)
        t["col"] = anchor["col"] - t["size_x"]
    else:  # no room in the row: the two share the anchor's width
        half = max(2, anchor["size_x"] // 2)
        t["col"], t["size_x"] = anchor["col"] + half, anchor["size_x"] - half
        anchor["size_x"] = half


def _insert_after(t: JsonDict, anchor: JsonDict, others: list[JsonDict]) -> bool:
    """BUG-101 (live): "put revenue by city next to revenue by category" cut the category chart to half width while
    the preview said it "stays where it is". When the anchor's row has no room, t goes right beside the anchor (to
    its right, else to its left when the anchor ends at the right edge) and the chart that was there moves on with
    the rest, in reading order, as words do when one is inserted: every chart keeps its size, the anchor keeps its
    place, and no hole is left where t was. False when the anchor is full width (then the two share its width) or
    the row already has room (t just goes there)."""
    band = [o for o in others if o is not anchor and o["row"] < anchor["row"] + anchor["size_y"]
            and anchor["row"] < o["row"] + o["size_y"]]  # fmt: skip
    a_end = anchor["col"] + anchor["size_x"]
    if anchor["size_x"] + 2 > GRID or _free_run(band, a_end) >= 2:
        return False
    w = min(t["size_x"], GRID - anchor["size_x"])
    if w < 2:
        return False
    t["size_x"] = w
    key = lambda c: (c["row"], c["col"])  # noqa: E731
    row0 = min([anchor["row"]] + [o["row"] for o in band])
    start = min(key(t), (row0, 0))
    base = sorted((o for o in others if key(o) >= start), key=key)
    stay = [o for o in others if o not in base]
    near = [o for o in base if o is not anchor and abs(o["row"] - anchor["row"]) <= 2 * anchor["size_y"]]
    best, score = None, None
    for x in [None] + near:  # at most one neighbour moves to another place in the order
        rest = [o for o in base if o is not x]
        for i in range(len(rest) + 1):
            seq = rest[:i] + [t] + rest[i:]
            for k in ([len(seq)] if x is None else range(len(seq) + 1)):
                order = seq if x is None else seq[:k] + [x] + seq[k:]
                at = _flow(order, start, stay)
                (tr, tc), (ar, ac) = at[id(t)], at[id(anchor)]
                if tr != ar or (tc != ac + anchor["size_x"] and tc + t["size_x"] != ac):
                    continue  # not side by side
                moved = sum(at[id(o)] != (o["row"], o["col"]) for o in base)
                rows = sum(abs(at[id(o)][0] - o["row"]) for o in base)
                this = ((ar, ac) != (anchor["row"], anchor["col"]), moved, rows)
                if score is None or this < score:
                    best, score = at, this
    if best is None:
        return False
    for c in base + [t]:
        c["row"], c["col"] = best[id(c)]
    return True


def _flow(seq: list[JsonDict], start: tuple[int, int], stay: list[JsonDict]) -> dict[int, tuple[int, int]]:
    """Where each chart of seq lands when they are laid out in reading order from start, past the charts that stay."""
    at: dict[int, tuple[int, int]] = {}
    row, col = start
    tall = max([o["row"] + o["size_y"] for o in stay if o["row"] <= row < o["row"] + o["size_y"]] + [row]) - row
    for c in seq:
        if col + c["size_x"] > GRID or any(  # wrap, also past a chart that stays put in this row
            o["row"] <= row < o["row"] + o["size_y"] and col < o["col"] + o["size_x"] and o["col"] < col + c["size_x"]
            for o in stay
        ):
            row, col, tall = row + max(tall, 1), 0, 0
        at[id(c)] = (row, col)
        col, tall = col + c["size_x"], max(tall, c["size_y"])
    return at


def _into_row(t: JsonDict, n: int, others: list[JsonDict]) -> None:
    """Put t in the Nth row of charts: in a free place of that row, else as a new row there (the rows below move
    down). A row past the last one is the end of the tab."""
    rows = chart_rows(others)
    if n > len(rows):
        t["row"], t["col"] = max([o["row"] + o["size_y"] for o in others] + [0]), 0
        return
    band = rows[n - 1]
    top = min(c["row"] for c in band)
    for start in sorted({0} | {c["col"] + c["size_x"] for c in band}):
        if _free_run(band, start) >= min(t["size_x"], GRID // MAX_PER_ROW):
            t["row"], t["col"] = top, start
            t["size_x"] = min(t["size_x"], _free_run(band, start))
            return
    for o in others:  # a new row of its own, where row N was
        if o["row"] >= top:
            o["row"] += t["size_y"]
    t["row"], t["col"] = top, 0


def _row_of(t: JsonDict, same_tab_others: list[JsonDict], row_number: int | None) -> list[JsonDict]:
    """The charts of one row of the tab: row N (1 = the first), or the row `t` starts in."""
    tab = [t] + same_tab_others
    if row_number:
        starts = sorted({c["row"] for c in tab})
        top = starts[min(int(row_number), len(starts)) - 1]
    else:
        top = t["row"]
    return sorted([c for c in tab if c["row"] == top], key=lambda c: c["col"])


def _slide_left(row: list[JsonDict], start: int = 0) -> None:
    """Charts of one row, left to right, put side by side from column `start` (BUG-119: a gap at the start of a
    row was "fixed" by moving one chart over the space, which left a gap after it)."""
    col = start
    for c in row:
        c["col"] = col
        col += c["size_x"]


def apply_layout(
    dashcards: list[JsonDict], target_id: int, action: str, size: JsonDict | None = None,
    together: list[int] | None = None, anchor: int | None = None, row_number: int | None = None,
) -> list[JsonDict]:  # fmt: skip
    """Return the dashboard's cards (clean copies) after one layout action on card `target_id`.
    Other cards on the same tab stay where they are unless the moved card lands on them: then they are pushed down.
    set_size: size = {"size_x": columns, "size_y": rows} (BUG-40: exact sizes, not steps). move_to_top with
    `together` (more dashcard ids): all of them form the first row(s) side by side in that order (BUG-17)."""
    cards = [dict(dc) for dc in clean_dashcards(dashcards)]
    target = next(dc for dc in cards if dc["id"] == target_id)
    target_tab = target.get("dashboard_tab_id")
    others = [dc for dc in cards if dc is not target]
    if action == "remove":
        return others
    same_tab_others = [o for o in others if o.get("dashboard_tab_id") == target_tab]
    t = target
    if action == "close_gap":
        line = _row_of(t, same_tab_others, row_number)
        if sum(c["size_x"] for c in line) <= GRID:
            _slide_left(line)
        return cards
    if action == "move_left":  # space on its left in its row: it and the charts after it close it up
        line = _row_of(t, same_tab_others, None)
        free = max((c["col"] + c["size_x"] for c in line if c["col"] < t["col"]), default=0)
        if free < t["col"]:
            _slide_left([c for c in line if c["col"] >= t["col"]], free)
            return cards
    t = target
    if action == "place_beside":
        near = next((o for o in same_tab_others if o["id"] == anchor), None)
        if near is not None and _insert_after(t, near, same_tab_others):
            return _settle(cards, sorted([t] + same_tab_others, key=lambda d: (d["row"], d["col"])))
    if action in ("place_beside", "move_to_row"):
        old = dict(t)
        rest = [o for o in same_tab_others]
        _close_gap(rest, old)
        if action == "place_beside":
            near = next((o for o in rest if o["id"] == anchor), None)
            if near is None:
                raise ValueError("The chart to put it beside is not on the same tab.")
            _beside(t, near, rest)
        else:
            _into_row(t, max(1, int(row_number or 1)), rest)
        return _settle(cards, [t] + sorted(rest, key=lambda d: (d["row"], d["col"])))
    tops = [t] + [next(dc for dc in cards if dc["id"] == i) for i in together or [] if i != target_id]
    if action == "move_to_top" and len(tops) == 1:
        if size:
            t["size_x"] = max(2, min(GRID, int(size.get("size_x") or t["size_x"])))
            t["size_y"] = max(2, min(40, int(size.get("size_y") or t["size_y"])))
        t["row"], t["col"] = 0, 0
    elif action == "move_to_top":
        start = 0
        while True:  # a heading or text box that opens the tab stays first
            opening = [c for c in same_tab_others if not c.get("card_id") and c["row"] == start and c not in tops]
            if not opening:
                break
            start = max(c["row"] + c["size_y"] for c in opening)
        row, col, tall = start, 0, 0
        fit = GRID // min(len(tops), MAX_PER_ROW)  # side by side: they share the row when too wide together
        squeeze = not (size or {}).get("size_x") and sum(c["size_x"] for c in tops[:MAX_PER_ROW]) > GRID
        for c in tops:
            if squeeze:
                c["size_x"] = min(c["size_x"], fit)
            c["size_x"] = max(2, min(GRID, int((size or {}).get("size_x") or c["size_x"])))
            c["size_y"] = max(2, min(40, int((size or {}).get("size_y") or c["size_y"])))
            if col + c["size_x"] > GRID:
                row, col, tall = row + tall, 0, 0
            c["row"], c["col"] = row, col
            col, tall = col + c["size_x"], max(tall, c["size_y"])
        rest = sorted([o for o in same_tab_others if o not in tops and o["row"] >= start],
                      key=lambda d: (d["row"], d["col"]))  # fmt: skip
        gap = min((o["row"] for o in rest), default=start)
        for o in rest:  # below the new first row(s), in the same order and places
            o["row"] += row + tall - gap
        return _settle(cards, list(tops) + rest)
    elif action == "set_size":
        t["size_x"] = max(2, min(GRID, int((size or {}).get("size_x") or t["size_x"])))
        t["size_y"] = max(2, min(40, int((size or {}).get("size_y") or t["size_y"])))
        t["col"] = min(t["col"], GRID - t["size_x"])
    elif action in ("move_up", "move_down"):
        if action == "move_up":
            above = [
                o
                for o in same_tab_others
                if o["row"] + o["size_y"] <= t["row"]
                and o["col"] < t["col"] + t["size_x"]
                and t["col"] < o["col"] + o["size_x"]
            ]
            t["row"] = max(above, key=lambda o: o["row"] + o["size_y"])["row"] if above else max(0, t["row"] - 4)
        else:
            below = [
                o
                for o in same_tab_others
                if o["row"] >= t["row"] + t["size_y"]
                and o["col"] < t["col"] + t["size_x"]
                and t["col"] < o["col"] + o["size_x"]
            ]
            t["row"] = min(below, key=lambda o: o["row"])["row"] + 1 if below else t["row"] + 4
    elif action == "move_left":
        t["col"] = max(0, t["col"] - 6)
    elif action == "move_right":
        t["col"] = min(GRID - t["size_x"], t["col"] + 6)
    elif action == "wider":
        t["size_x"] = min(GRID, t["size_x"] + 4)
        t["col"] = min(t["col"], GRID - t["size_x"])
    elif action == "narrower":
        t["size_x"] = max(4, t["size_x"] - 4)
    elif action == "full_width":
        t["col"], t["size_x"] = 0, GRID
    elif action == "taller":
        t["size_y"] += 2
    elif action == "shorter":
        t["size_y"] = max(2, t["size_y"] - 2)
    placed = [t]
    for o in sorted(same_tab_others, key=lambda d: (d["row"], d["col"])):
        moved = True
        while moved:
            moved = False
            for p in placed:
                if overlaps(o, p):
                    o["row"] = p["row"] + p["size_y"]
                    moved = True
        placed.append(o)
    return cards


def _settle(cards: list[JsonDict], order: list[JsonDict]) -> list[JsonDict]:
    """Cards in `order` keep their places unless one lands on an earlier one: then it moves down."""
    done: list[JsonDict] = []
    for o in order:
        moved = True
        while moved:
            moved = False
            for p in done:
                if overlaps(o, p):
                    o["row"] = p["row"] + p["size_y"]
                    moved = True
        done.append(o)
    return cards


def position_text(dc: JsonDict | None) -> str:
    if dc is None:
        return "Removed from this dashboard"
    return f"{dc['size_x']} of {GRID} columns wide, {dc['size_y']} rows tall, at column {dc['col'] + 1}, row {dc['row'] + 1}"


def _top_spot(cards: list[JsonDict], sx: int, sy: int) -> tuple[int, int]:
    """A place at the top for a new card (BUG-16: "at the top" went to the bottom): below a heading that opens the
    tab, then a new first row (the cards below move down). Several new charts asked at the top sit side by side in
    the order given: a new chart goes beside the top row only when that row holds just charts newer than all the
    others (the ones added at the top just before it), never beside the dashboard's own charts."""
    start = 0
    while True:  # headings and text boxes that open the tab stay first
        opening = [c for c in cards if not c.get("card_id") and c["row"] == start]
        if not opening:
            break
        start = max(c["row"] + c["size_y"] for c in opening)
    box = {"row": start, "size_y": sy, "size_x": sx, "col": 0}
    band = [c for c in cards if overlaps(dict(box, size_x=GRID), c)]
    rest = [c.get("card_id") or 0 for c in cards if c not in band]
    newest = bool(band) and all(c.get("card_id") and c["row"] == start for c in band) and (
        min(c["card_id"] for c in band) > max(rest, default=0))  # fmt: skip
    if not band or newest:
        for col in sorted({0} | {c["col"] + c["size_x"] for c in band}):
            if col + sx <= GRID and not any(overlaps(dict(box, col=col), c) for c in cards):
                return start, col
    for c in cards:
        if c["row"] >= start:
            c["row"] += sy
    return start, 0


def free_spot(cards: list[JsonDict], sx: int, sy: int) -> tuple[int, int]:
    """Where a new sx x sy card goes: the first empty place it fits in, top to bottom and left to right (next to a
    card that leaves room on its row, or in a hole), else a new row at the end. Live: a half-width chart went to a
    new row at the bottom while the first row had a free half beside "Total Customers"."""
    bottom = max([c["row"] + c["size_y"] for c in cards], default=0)
    rows = sorted({0} | {c["row"] for c in cards} | {c["row"] + c["size_y"] for c in cards})
    cols = sorted({0} | {c["col"] + c["size_x"] for c in cards})
    for row in rows:
        if row >= bottom:
            break
        for col in cols:
            box = {"row": row, "col": col, "size_x": sx, "size_y": sy}
            if col + sx <= GRID and not any(overlaps(box, c) for c in cards):
                return row, col
    return bottom, 0


def add_dashcard(dashcards: list[JsonDict], card_id: int, like: JsonDict | None = None) -> list[JsonDict]:
    """The dashboard's cards plus one new card in the first empty place it fits, else at the bottom (id -1 tells
    Metabase it is new)."""
    cards = clean_dashcards(dashcards)
    tab_id = (like or {}).get("dashboard_tab_id")
    same_tab = [c for c in cards if c.get("dashboard_tab_id") == tab_id] if tab_id is not None else cards
    bottom = max([c["row"] + c["size_y"] for c in same_tab], default=0)
    sx = min(GRID, (like or {}).get("size_x", 12))
    sy = (like or {}).get("size_y", 6)
    row, col = bottom, 0
    last = [c for c in same_tab if c["row"] + c["size_y"] == bottom]  # the bottom row: is there room next to it?
    if (like or {}).get("at_top"):
        row, col = _top_spot(same_tab, sx, sy)
    elif last:
        row, col = free_spot(same_tab, sx, sy)
    mappings = [
        dict(pm, card_id=card_id) for pm in (like or {}).get("parameter_mappings") or []
    ]  # same filters as the source chart
    new_card = {
        "id": -1,
        "card_id": card_id,
        "row": row,
        "col": col,
        "size_x": sx,
        "size_y": sy,
        "parameter_mappings": mappings,
        "series": [],
        "visualization_settings": {},
    }
    if tab_id is not None:
        new_card["dashboard_tab_id"] = tab_id
    cards.append(new_card)
    return cards


def _is_chart(dc: JsonDict) -> bool:
    return bool(dc.get("card_id") or (dc.get("card") or {}).get("id"))


def tab_ids(tabs: list[JsonDict], names: list[str] | None) -> list[Any]:
    """The ids of the named tabs (all tabs when no names; [None] for a dashboard without tabs).
    Raises ValueError naming a tab that does not exist."""
    if not tabs:
        if names:
            raise ValueError("This dashboard has no tabs: leave tabs out to arrange every chart.")
        return [None]
    if not names:
        return [t["id"] for t in tabs]
    by_name = {str(t.get("name", "")).strip().lower(): t["id"] for t in tabs}
    missing = [n for n in names if str(n).strip().lower() not in by_name]
    if missing:
        raise ValueError(f"There is no tab called {missing[0]}. Tabs: {', '.join(t.get('name', '') for t in tabs)}.")
    return [by_name[str(n).strip().lower()] for n in names]


def usual_size(dashcards: list[JsonDict], tabs: list[Any]) -> tuple[int, int]:
    """(charts per row, height) most charts on these tabs already have: the default when the user did not say."""
    charts = [dc for dc in dashcards if _is_chart(dc) and dc.get("dashboard_tab_id") in tabs]
    if not charts:
        return 2, 6

    def most(values: list[int]) -> int:
        return max(set(values), key=lambda v: (values.count(v), v))

    width = most([dc["size_x"] for dc in charts])
    return max(1, min(MAX_PER_ROW, round(GRID / width))), most([dc["size_y"] for dc in charts])


def arrange(dashcards: list[JsonDict], tabs: list[Any], per_row: int | None, height: int | None) -> list[JsonDict]:
    """Every chart on these tabs the same size, `per_row` to a row, in their reading order (top to bottom, left to
    right). Headings and text boxes stay full width where they were in that order. Other tabs are untouched.
    per_row / height None: each tab keeps the size most of its charts already have (the odd ones out join them)."""
    cards = [dict(dc) for dc in clean_dashcards(dashcards)]
    asked = (per_row, height)
    for tab in tabs:
        usual = usual_size(dashcards, [tab])
        per_row, height = asked[0] or usual[0], asked[1] or usual[1]
        width = GRID // per_row
        row = 0
        line: list[JsonDict] = []

        def flush() -> None:
            nonlocal row, line
            for i in range(0, len(line), per_row):
                for j, dc in enumerate(line[i : i + per_row]):
                    dc["row"], dc["col"], dc["size_x"], dc["size_y"] = row, j * width, width, height
                row += height
            line = []

        for dc in sorted((c for c in cards if c.get("dashboard_tab_id") == tab), key=lambda d: (d["row"], d["col"])):
            if _is_chart(dc):
                line.append(dc)
            else:  # a heading or text: its own full-width row
                flush()
                dc["row"], dc["col"], dc["size_x"] = row, 0, GRID
                row += dc["size_y"]
        flush()
    return cards


def arranged(dash: JsonDict, p: Proposal) -> list[JsonDict]:
    """The dashboard's cards after an arrange proposal (tabs found by name: ids differ on the preview copy)."""
    a = p["arrange"]
    return arrange(dash["dashcards"], tab_ids(dash.get("tabs") or [], a.get("tabs")), a["per_row"], a["height"])


def arrange_text(
    dash: JsonDict, tabs: list[Any], per_row: int | None = None, height: int | None = None, after: bool = False
) -> str:
    """How the charts on these tabs are laid out, in words (the Before, or with after=True the After, of an
    arrange proposal; per_row / height None there: each tab's usual size)."""
    charts = [dc for dc in dash["dashcards"] if _is_chart(dc) and dc.get("dashboard_tab_id") in tabs]
    count = f"{len(charts)} chart{'' if len(charts) == 1 else 's'}"
    if after:
        per_tab: dict[Any, str] = {}
        for tab in tabs:
            usual = usual_size(dash["dashcards"], [tab])
            n, h = per_row or usual[0], height or usual[1]
            per_tab[tab] = f"{n} per row, each {GRID // n} of {GRID} columns wide and {h} rows tall"
        if len(set(per_tab.values())) == 1:
            return f"{count}, {next(iter(per_tab.values()))}"
        names = {t["id"]: t.get("name") for t in dash.get("tabs") or []}
        return f"{count}; " + "; ".join(f"{names.get(t)}: {v}" for t, v in per_tab.items())
    sizes = sorted({(dc["size_x"], dc["size_y"]) for dc in charts}, key=lambda s: (-s[0], -s[1]))
    if len(sizes) == 1:
        return f"{count}, each {sizes[0][0]} of {GRID} columns wide and {sizes[0][1]} rows tall"
    shown = ", ".join(f"{x}x{y}" for x, y in sizes[:4]) + (" ..." if len(sizes) > 4 else "")
    return f"{count} in {len(sizes)} sizes (columns x rows: {shown})"


def _after(dash: JsonDict, p: Proposal, target: JsonDict | None, live: JsonDict | None = None) -> list[JsonDict]:
    """The cards after the change. `live`: when `dash` is the preview copy, the live dashboard, to find each chart's
    copy there (a deep copy gives the charts new ids)."""
    if p.get("layout_action") == ARRANGE:
        return arranged(dash, p)
    assert target is not None
    args = p.get("layout_args") or {}
    together = []
    for cid in args.get("together") or []:
        dc = _in_copy(live, dash, cid) if live is not None else dashcard_for_chart(dash, cid)
        if dc is None:
            raise m.MetabaseError("One of the charts to move is no longer on the dashboard.")
        together.append(dc["id"])
    anchor = None
    if args.get("beside") is not None:
        near = _in_copy(live, dash, args["beside"]) if live is not None else dashcard_for_chart(dash, args["beside"])
        if near is None:
            raise m.MetabaseError("The chart to put it beside is no longer on the dashboard.")
        anchor = near["id"]
    return apply_layout(dash["dashcards"], target["id"], p["layout_action"], args.get("size"), together, anchor,
                        args.get("row"))  # fmt: skip


def preview_layout(p: Proposal) -> JsonDict:
    """Copy the dashboard, then rearrange the COPY. The live dashboard is untouched."""
    live = m.get_dashboard(p["dashboard_id"])
    whole = p.get("layout_action") == ARRANGE
    live_target = None if whole else dashcard_for_chart(live, p["chart_id"])
    if live_target is None and not whole:
        raise m.MetabaseError("That chart is no longer on the dashboard.")
    # Validate tabs & geometry on the live dashboard before creating a draft in Metabase
    build_dashboard_layout_payload(live, _after(live, p, live_target))
    draft = m.copy_dashboard(p["dashboard_id"], f"[Draft] {live.get('name', 'Dashboard')}")
    p["draft_id"] = draft["id"]
    p["draft_deep"] = bool(draft.get("deep_copy"))
    p["draft_cards"] = draft.get("card_ids") or []  # a deep copy's chart copies, deleted with it
    try:
        copy = m.get_dashboard(draft["id"])
        target = None if whole else _in_copy(live, copy, p["chart_id"])
        if target is None and not whole:
            raise m.MetabaseError("That chart is not on the draft copy of the dashboard.")
        moved = _after(copy, p, target, live)
        payload = build_dashboard_layout_payload(copy, moved)
        m.update_dashboard(draft["id"], payload)
        m.publish_dashboard(draft["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": draft["id"]}


def approve_layout(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    fresh = m.get_dashboard(p["dashboard_id"])
    if signature(fresh["dashcards"]) != p["old_sig"]:
        return {
            "status": "stale",
            "message": "The dashboard layout was changed by someone else since the proposal. Please ask again.",
        }
    target = None if p.get("layout_action") == ARRANGE else dashcard_for_chart(fresh, p["chart_id"])
    if target is None and p.get("layout_action") != ARRANGE:
        return {"status": "stale", "message": "That chart is no longer on the dashboard."}
    try:
        moved = _after(fresh, p, target)
    except ValueError as e:  # a tab it arranges was renamed or removed since
        return {"status": "stale", "message": str(e)}
    payload = build_dashboard_layout_payload(fresh, moved)
    p["before_state"] = {
        "dashcards": clean_dashcards(fresh["dashcards"]),
        "tabs": clean_tabs(fresh.get("tabs") or []),
        "after_sig": signature(moved),
    }
    backup_id = backup(f"layout_{p['dashboard_id']}", p["before_state"])
    m.update_dashboard(p["dashboard_id"], payload)
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_id": backup_id}


def layout_matches(p: Proposal) -> bool:
    """True while the dashboard is still exactly as our approved change left it (so Undo is safe)."""
    cards = m.get_dashboard(p["dashboard_id"])["dashcards"]
    return p["before_state"]["after_sig"] in (signature(cards), signature_by_id(cards))


def undo_layout(p: Proposal) -> JsonDict:
    """Put the saved cards back. A card that was removed no longer has its id, so it is re-added with a new one."""
    fresh = m.get_dashboard(p["dashboard_id"])
    current_ids = {dc["id"] for dc in fresh["dashcards"]}
    restored, fresh_id = [], -1
    for dc in p["before_state"]["dashcards"]:
        dc = dict(dc)
        if dc["id"] not in current_ids:
            dc["id"], fresh_id = fresh_id, fresh_id - 1
        restored.append(dc)
    payload = build_dashboard_layout_payload(fresh, restored)
    m.update_dashboard(p["dashboard_id"], payload)
    p["status"] = "undone"
    return {"status": "undone"}
