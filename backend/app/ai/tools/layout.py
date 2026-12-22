"""Gemini tools: move, resize or remove one chart (propose_layout), or lay out every chart at once (propose_arrange)."""

import re
import uuid
from typing import Any, cast

from app.ai.intent import wants
from app.ai.tools.context import Context, kind_named, size_asked, whole_layout
from app.changes.layout import (
    ARRANGE,
    GRID,
    LAYOUT_ACTIONS,
    MAX_PER_ROW,
    WIDTHS,
    LayoutValidationError,
    apply_layout,
    arrange,
    arrange_text,
    build_dashboard_layout_payload,
    position_text,
    signature,
    tab_ids,
    usual_size,
)
from app.core.types import JsonDict, ToolResult
from app.integrations.shapes import dashcard_for_chart

_GENERIC_WORDS = {"the", "and", "by", "of", "for", "per", "chart", "charts", "count", "total", "number"}


def _words(text: Any) -> list[str]:
    return [w[:5] for w in re.findall(r"[a-z0-9]+", str(text).lower()) if len(w) > 2 and w not in _GENERIC_WORDS]


def charts_named(dash: JsonDict, said: str) -> list[tuple[int, str]]:
    """(chart id, name) of the charts the user's words name, in the order they are named: by full name, or by a
    word only that chart's name has ("the signup chart")."""
    charts = [(int((dc.get("card") or {})["id"]), str((dc.get("card") or {}).get("name") or ""))
              for dc in dash.get("dashcards", []) if (dc.get("card") or {}).get("id")]  # fmt: skip
    low, said_words = said.lower(), _words(said)
    found: list[tuple[int, int, str]] = []
    for cid, name in charts:
        others = {w for c, n in charts if c != cid for w in _words(n)}
        own = [w for w in _words(name) if w not in others]
        if name and name.lower() in low:
            found.append((low.index(name.lower()), cid, name))
        elif own and any(w in said_words for w in own):
            at = min(m.start() for w in own if w in said_words for m in [re.search(rf"\b{w}", low)] if m)
            found.append((at, cid, name))
    return [(cid, name) for _, cid, name in sorted(found)]


def _size(dc: JsonDict, width: Any, height: Any, times: Any) -> JsonDict | str:
    """Exact sizes (BUG-40: "both half width" became a third, "twice as tall" 6 -> 8 rows)."""
    out: JsonDict = {}
    if width not in (None, ""):
        w = str(width).lower().replace(" ", "_").replace("-", "_")
        if w in WIDTHS:
            out["size_x"] = WIDTHS[w]
        elif w.isdigit() and 2 <= int(w) <= GRID:
            out["size_x"] = int(w)
        else:
            return f"width must be one of {', '.join(WIDTHS)} or a number of columns (2 to {GRID})."
    try:
        if height not in (None, ""):
            out["size_y"] = int(height)
        elif times not in (None, ""):
            out["size_y"] = round(dc["size_y"] * float(times))
    except (TypeError, ValueError):
        return "height must be rows (a whole number) and times a number such as 2 or 0.5."
    if "size_y" in out and not 2 <= out["size_y"] <= 40:
        return "The height must be 2 to 40 rows."
    return out


_BESIDE = re.compile(r"\b(beside|next to|alongside|(to the )?(right|left) of|same row as)\b", re.I)
_ORDINAL_ROW = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4,
                "fifth": 5, "5th": 5, "last": 99}  # fmt: skip
_ROW_N = re.compile(r"\b(?:(" + "|".join(_ORDINAL_ROW) + r")\s+row|row\s+(\d{1,2}))\b", re.I)
# a row as where the chart goes ("put it on the second row"), not which row to fix ("rearrange second row", BUG-119)
_TO_ROW = re.compile(r"\b(?:to|into|onto|on|in)\s+(?:the\s+)?(?:" + "|".join(_ORDINAL_ROW) + r")\s+row|"
                     r"\b(?:to|into|onto|on|in)\s+row\s+\d{1,2}\b", re.I)  # fmt: skip
# "there is a gap at first place", "empty space", "move all two charts to left": the row closes up (BUG-119)
_WHOLE_DASHBOARD = re.compile(r"\b(all (?:the )?(?:charts|rows)|every (?:chart|row)|whole (?:dashboard|page|layout)|"
                              r"(?:the )?(?:entire|full) (?:dashboard|layout)|per row|in a row each|rearrange everything|"
                              r"all gaps|every gap|all the gaps)\b", re.I)  # fmt: skip
_GAP = re.compile(
    r"\b(gaps?|empty (?:space|spot|place)|blank (?:space|spot)|white ?space|space (?:at|on) the "
    r"(?:start|left|beginning))\b|\b(?:all|both|two|these|those|them)\b[^.?!]{0,45}\bleft\b",
    re.I,
)


_GROUP_MOVES = ("move_to_top", "place_beside", "move_to_row", "move_up", "move_down")


def kind_group(ctx: Context, dashboard_id: int, dash: JsonDict, dc: JsonDict, action: str) -> list[tuple[int, str]]:
    """[(chart id, name)] of every chart of this chart's type on its tab, in reading order, when the user named them
    as a group to move ("all the number tiles in one row at the top", "the KPIs side by side"); else []."""
    shown = ctx.charts_on(dashboard_id).get(int((dc.get("card") or {}).get("id") or 0)) or {}
    display = str(shown.get("display") or "")
    if action not in _GROUP_MOVES or not ctx.said or not kind_named(ctx.said, display):
        return []
    tiles = sorted((x for x in dash["dashcards"] if x.get("dashboard_tab_id") == dc.get("dashboard_tab_id")
                    and (x.get("card") or {}).get("id")
                    and (ctx.charts_on(dashboard_id).get(x["card"]["id"]) or {}).get("display") == display),
                   key=lambda x: (x.get("row") or 0, x.get("col") or 0))  # fmt: skip
    group = list(dict.fromkeys((x["card"]["id"], x["card"].get("name") or "") for x in tiles))
    return group if len(group) >= 2 else []


def _placement_read(ctx: Any, dash: JsonDict, chart_id: int) -> tuple[str, Any] | None | bool:
    """Where the user puts the chart, as the AI reads their words (judge.py); False when there is no reading (the
    older word check decides). Kept only when it names a real chart of this dashboard or a row number."""
    from app.ai import judge

    if getattr(ctx, "judge", None) is None:
        return False
    cache = ctx.placed
    key = (ctx.said, chart_id)
    if key in cache:
        return cast(tuple[str, Any] | None, cache[key])
    charts = {int(c["card"]["id"]): str(c["card"].get("name") or "") for c in dash.get("dashcards") or []
              if (c.get("card") or {}).get("id")}  # fmt: skip
    listed = "; ".join(f"{i}: {n}" for i, n in charts.items())
    verdict = judge.ask(ctx, (
        f'The user wrote: "{ctx.said}". The chart being placed is {chart_id} ({charts.get(chart_id, "")}). The '
        f"dashboard's charts (id: name): {listed}. Where do they want it? Answer one of "
        '{"place": "beside", "chart": <id of the chart it goes next to>}, {"place": "row", "row": <row number, 1 = '
        'top, 99 = last>} (only when the row is where it GOES, not which row to fix), {"place": "close_gap", "row": '
        '<row number or null>} (they ask to close a gap or empty space), or {"place": null} (none of these).'
    ))  # fmt: skip
    if verdict is None:
        return False
    place, out = verdict.get("place"), None
    if place == "beside" and verdict.get("chart") in charts and verdict.get("chart") != chart_id:
        out = ("place_beside", verdict["chart"])
    elif place == "row" and isinstance(verdict.get("row"), int) and 1 <= verdict["row"] <= 99:
        out = ("move_to_row", verdict["row"])
    elif place == "close_gap":
        row = verdict.get("row")
        out = ("close_gap", row if isinstance(row, int) and 1 <= row <= 99 else None)
    cache[key] = out
    return out


def placement_asked(dash: JsonDict, said: str, chart_id: int, ctx: Any = None) -> tuple[str, Any] | None:
    """Where the user's words put the chart: ("place_beside", chart id) for "beside Order Count by Status" (that
    chart stays put), ("move_to_row", n) for "on the second row". None when they say neither. Live: "beside X"
    moved both charts to the top; "on second row" went to row 1. The AI's reading when there is one, else words."""
    read = _placement_read(ctx, dash, chart_id) if ctx is not None else False
    if read is not False:
        return cast(tuple[str, Any] | None, read)
    said = said or ""
    if _GAP.search(said):
        row = _ROW_N.search(said)
        n = (_ORDINAL_ROW[row.group(1).lower()] if row.group(1) else int(row.group(2))) if row else None
        return "close_gap", n
    hit = _BESIDE.search(said)
    if hit:
        after = [c for c, _ in charts_named(dash, said[hit.end() :]) if c != chart_id]
        if after:
            return "place_beside", after[0]
    row = _ROW_N.search(said)
    if row and _TO_ROW.search(said):
        n = _ORDINAL_ROW[row.group(1).lower()] if row.group(1) else int(row.group(2))
        return "move_to_row", n
    return None


def propose_layout(
    ctx: Context, chart_id: Any = None, action: str = "", width: Any = None, height: Any = None, times: Any = None,
    together_with: list[Any] | None = None, beside: Any = None, row: Any = None,
) -> ToolResult:  # fmt: skip
    if chart_id is None and action == "close_gap" and ctx.dashboard_ids:  # live: a gap in a row names no chart
        cards = ctx.dashboard(min(ctx.dashboard_ids)).get("dashcards") or []
        first = sorted((c for c in cards if (c.get("card") or {}).get("id")),
                       key=lambda c: (c.get("row") or 0, c.get("col") or 0))  # fmt: skip
        chart_id = first[0]["card"]["id"] if first else None
    if chart_id is None:
        return {"error": "propose_layout needs chart_id: the chart to move or resize."}
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    asked = placement_asked(ctx.dashboard(dashboard_id), ctx.said, chart_id, ctx) if action != "remove" else None
    if asked and (action in ("move_to_top", "move_up", "move_down", "move_left", "move_right", "place_beside",
                             "move_to_row", "close_gap")
                  or (asked[0] == "close_gap" and action in ("full_width", "set_size", "wider"))):  # fmt: skip
        action, together_with = asked[0], None  # the user's own words decide where it goes
        beside, row = (asked[1], None) if asked[0] == "place_beside" else (None, asked[1])
        if action == "close_gap":  # BUG-122: "gap on the left" sent as move_to_top + width full became a resize
            width = height = times = None
    if any(v not in (None, "") for v in (width, height, times)) and action not in ("move_to_top",):
        action = "set_size"
    if action not in LAYOUT_ACTIONS:
        return {"error": f"Unknown layout action '{action}'. Use one of: {', '.join(LAYOUT_ACTIONS)}."}
    guard = whole_layout(ctx, dashboard_id, {"chart_id": chart_id, "action": action})
    if guard:
        return {"error": guard}
    dash = ctx.dashboard(dashboard_id)
    dc = dashcard_for_chart(dash, chart_id)
    if dc is None:
        return {"error": "That chart is not on the dashboard any more."}
    args: JsonDict = {}
    anchor_dc = None
    if action == "place_beside":
        anchor_dc = dashcard_for_chart(dash, int(beside)) if str(beside or "").isdigit() else None
        if anchor_dc is None or int(beside) == chart_id:
            return {"error": "place_beside needs beside: the id of another chart on this dashboard."}
        if anchor_dc.get("dashboard_tab_id") != dc.get("dashboard_tab_id"):
            return {"error": "The two charts are on different tabs: move it to that tab first (propose_move_to_tab)."}
        args["beside"] = int(beside)
    if action == "move_to_row":
        if not str(row or "").isdigit() or int(row) < 1:
            return {"error": "move_to_row needs row: 1 for the first row of charts, 2 for the second ..."}
        args["row"] = int(row)
    if action == "close_gap" and str(row or "").isdigit() and int(row) >= 1:
        args["row"] = int(row)  # that row of the chart's tab (else the chart's own row)
    if action in ("set_size", "move_to_top") and any(v not in (None, "") for v in (width, height, times)):
        size = _size(dc, width, height, times)
        if isinstance(size, str):
            return {"error": size}
        args["size"] = size
    elif action == "set_size":
        return {"error": "Give width (full, half, third, quarter ...) and/or height or times for set_size."}
    if action == "move_to_top" and ctx.said:
        named = charts_named(dash, ctx.said)
        if len(named) >= 2 and chart_id in [c for c, _ in named]:
            got = [int(c) for c in together_with or [] if str(c).isdigit()]
            if chart_id != named[0][0] or got != [c for c, _ in named[1:]]:  # BUG-17: "X and Y to the top" moved
                # only X, or put Y first
                order = ", ".join(f"{n} ({c})" for c, n in named)
                return {"error": f"The user asked for these charts at the top: {order}. Move them in ONE call: "
                                 f"chart_id {named[0][0]} with together_with "
                                 f"{[c for c, _ in named[1:]]} (side by side, in the order asked)."}  # fmt: skip
    group = kind_group(ctx, dashboard_id, dash, dc, action)
    if group:
        moved = {int(c) for c in together_with or [] if str(c).isdigit()} | {chart_id}
        if action != "move_to_top" or moved != {c for c, _ in group}:  # live (fix re-test): the 3 number tiles moved
            names_ = ", ".join(f"{n} ({c})" for c, n in group)  # one at a time pushed each other out of the row
            return {"error": f"The user asked to move all these charts together: {names_}. Move them in ONE call: "
                             f"propose_layout move_to_top, chart_id {group[0][0]} with together_with "
                             f"{[c for c, _ in group[1:]]} (they share the top row)."}  # fmt: skip
    together, names = [], []
    for cid in together_with or []:
        if action != "move_to_top":
            return {"error": "together_with is for move_to_top: the charts that go to the top with this one."}
        other = dashcard_for_chart(dash, int(cid)) if str(cid).isdigit() else None
        if other is None:
            return {"error": f"Chart {cid} is not on this dashboard."}
        if other.get("dashboard_tab_id") != dc.get("dashboard_tab_id"):
            return {"error": "Charts moved to the top together must be on the same tab."}
        if int(cid) != chart_id and other["id"] not in together:
            together.append(other["id"])
            names.append((other.get("card") or {}).get("name") or f"chart {cid}")
    if together:
        args["together"] = [int(c) for c in together_with or [] if str(c).isdigit() and int(c) != chart_id]
    after = apply_layout(dash["dashcards"], dc["id"], action, args.get("size"), together,
                         anchor_dc["id"] if anchor_dc else None, args.get("row"))  # fmt: skip
    try:
        build_dashboard_layout_payload(dash, after)
    except LayoutValidationError as e:
        return {"error": str(e)}
    new_dc = next((x for x in after if x["id"] == dc["id"]), None)
    old_txt, new_txt = position_text(dc), position_text(new_dc)
    if names:
        widths = sorted({x["size_x"] for x in after if x["id"] in [dc["id"], *together]})
        new_txt = (f"At the top, side by side in this order: {(dc.get('card') or {}).get('name')}, " + ", ".join(names)
                   + f" ({' / '.join(map(str, widths))} of {GRID} columns wide)")  # fmt: skip
    if anchor_dc is not None:  # BUG-101: says what really happens to that chart (it said "stays" when it was halved)
        a_after = next((x for x in after if x["id"] == anchor_dc["id"]), anchor_dc)
        spot = lambda x: (x["row"], x["col"], x["size_x"], x["size_y"])  # noqa: E731
        fate = ("which stays where it is" if spot(a_after) == spot(anchor_dc) else
                "which keeps its size" if a_after["size_x"] == anchor_dc["size_x"] else
                f"which becomes {a_after['size_x']} of {GRID} columns wide")  # fmt: skip
        others_moved = any(spot(x) != spot(y) for x in after for y in dash["dashcards"]
                           if x["id"] == y["id"] and x["id"] not in (dc["id"], anchor_dc["id"]))  # fmt: skip
        more = "; other charts move along to make room" if others_moved else ""
        new_txt = f'Beside "{(anchor_dc.get("card") or {}).get("name")}", {fate}{more}: {new_txt}'
    elif action == "move_to_row":
        new_txt = f"In row {args['row']} of charts: {new_txt}"
    if action in ("close_gap", "move_left"):  # say every chart that moves, not only the one named (BUG-119)
        was_at = {x["id"]: x["col"] for x in dash["dashcards"]}
        shifted = [x for x in after if x["id"] in was_at and x["col"] != was_at[x["id"]]]
        if action == "close_gap" or any(x["id"] != dc["id"] for x in shifted):
            title_of = {x["id"]: (x.get("card") or {}).get("name") for x in dash["dashcards"]}
            who = ", ".join(str(title_of.get(x["id"]) or "a text box") for x in shifted)
            old_txt = "A gap in the row" if action == "close_gap" else old_txt
            if shifted:
                new_txt = f"The row closes up from the left, order and sizes kept: {who} move left"
    if signature(after) == signature(dash["dashcards"]):  # live: "A gap in the row" previewed with nothing moved
        if action == "close_gap":
            return {"error": "That row has no gap: its charts already start at the left with no space between them. "
                    "Tell the user so, and ask which row they mean."}  # fmt: skip
        return {"error": "That would not change anything (the chart is already there, or at its limit)."}
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "layout",
        "chart_id": chart_id,
        "field": "layout",
        "dashboard_id": dashboard_id,
        "chart_name": (dc.get("card") or {}).get("name"),
        "layout_action": action,
        "layout_args": args or None,
        "old_sig": signature(dash["dashcards"]),
        "old": old_txt,
        "new": new_txt,
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "from": old_txt,
        "to": new_txt,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


def propose_arrange(
    ctx: Context,
    dashboard_id: int | None = None,
    per_row: int | None = None,
    height: int | None = None,
    tabs: list[Any] | None = None,
) -> ToolResult:
    """Every chart on the dashboard (or on the named tabs) the same size, per_row to a row, in reading order."""
    if dashboard_id is None or dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    said = ctx.said or ""
    gap = wants(ctx, "close_gap", lambda: bool(_GAP.search(said)))
    if gap and not wants(ctx, "arrange_all", lambda: bool(_WHOLE_DASHBOARD.search(said))):  # "second row has a gap"
        return {"error": "The user asked to close a gap in one row, not to rearrange every chart: use propose_layout "
                "with action close_gap (row: the row they name)."}  # fmt: skip
    dash = ctx.dashboard(dashboard_id)
    names = [str(t).strip() for t in tabs or [] if str(t).strip()] or None
    try:
        ids = tab_ids(dash.get("tabs") or [], names)
    except ValueError as e:
        return {"error": str(e)}
    try:
        per_row = int(per_row) if per_row is not None else None
        height = int(height) if height is not None else None
    except (TypeError, ValueError):
        return {"error": "per_row and height must be whole numbers."}
    if per_row is not None and not 1 <= per_row <= MAX_PER_ROW:
        return {"error": f"per_row must be 1 to {MAX_PER_ROW} ({GRID} columns: 1 = full width, 2 = half, 3, 4)."}
    if height is not None and not 2 <= height <= 20:
        return {"error": "height must be 2 to 20 rows (6 is the usual chart height)."}
    guard = size_not_asked(ctx, dash, ids, per_row, height)
    if guard:
        return {"error": guard}
    rules = {k: r for k, r in ctx.rules(dashboard_id).items() if r["scope"] == "dashboard"}  # its own rule first
    if per_row is None and "per_row" in rules:
        per_row = max(1, min(MAX_PER_ROW, int(rules["per_row"]["value"])))
    if height is None and "chart_height" in rules:
        height = max(2, min(20, int(rules["chart_height"]["value"])))
    after = arrange(dash["dashcards"], ids, per_row, height)
    try:
        build_dashboard_layout_payload(dash, after)
    except LayoutValidationError as e:
        return {"error": str(e)}
    if signature(after) == signature(dash["dashcards"]):
        return {"error": "The charts are already laid out like that."}
    all_tabs = names is None or len(set(ids)) == len(dash.get("tabs") or [])
    tab_names = [str(t.get("name")) for t in dash.get("tabs") or [] if t["id"] in ids]
    where = "All charts" if all_tabs else f"Charts on {', '.join(tab_names)}"
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "layout",
        "chart_id": 0,  # the whole dashboard, not one chart
        "field": "layout",
        "dashboard_id": dashboard_id,
        "chart_name": where,
        "layout_action": ARRANGE,
        "arrange": {"per_row": per_row, "height": height, "tabs": names, "all_tabs": all_tabs},
        "old_sig": signature(dash["dashcards"]),
        "old": arrange_text(dash, ids),
        "new": arrange_text(dash, ids, per_row, height, after=True),
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "to": ctx.proposals[pid]["new"],
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


def size_not_asked(
    ctx: Context, dash: dict[str, Any], tabs: list[Any], per_row: int | None, height: int | None
) -> str | None:
    """A size the user did not ask for ("why is the last chart not like the others"): the odd charts must join the
    size most charts have, not the other way round. Outside a chat (approve) there is nothing to check."""
    if not ctx.said or size_asked(ctx.said) or size_asked(ctx.last_ask):
        return None
    usual = {usual_size(dash["dashcards"], [t]) for t in tabs}
    if (per_row is None or {u[0] for u in usual} == {per_row}) and (
        height is None or {u[1] for u in usual} == {height}
    ):
        return None
    return (
        "The user did not ask for a size. Leave per_row and height out: each tab then keeps the size most of its "
        "charts already have, and the charts that differ are made like the others."
    )


DECLARATIONS = [  # what Gemini is told about these tools
    {
        "name": "propose_layout",
        "description": (
            "Propose ONE layout change for one chart on the open dashboard: move it, resize it, or remove it from this "
            "dashboard (the chart itself is kept). Nothing changes until the user approves. Actions: "
            + ", ".join(LAYOUT_ACTIONS)
            + '. close_gap: a row with empty space ("there is a gap", "move them to the left") closes up from '
            "the left, every chart in it moving, order and sizes kept (row: which row of the tab)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer", "description": "The chart. Not needed for close_gap with row."},
                "action": {"type": "string", "enum": list(LAYOUT_ACTIONS)},
                "width": {
                    "type": "string",
                    "description": "For an exact width (action set_size, or with "
                    "move_to_top): full, half, third, two_thirds, quarter, three_quarters, or columns (of "
                    f'{GRID}). "Both half width" = half for each.',
                },
                "height": {"type": "integer", "description": "Exact height in rows (set_size)."},
                "times": {
                    "type": "number",
                    "description": "Height as a multiple of the current one: twice as "
                    "tall = 2, half as tall = 0.5 (set_size).",
                },
                "beside": {
                    "type": "integer",
                    "description": "place_beside: the chart id to put it next to (that " "chart stays where it is).",
                },
                "row": {
                    "type": "integer",
                    "description": "move_to_row: 1 = first row of charts, 2 = second ... "
                    "close_gap: the row to close up (else the chart's own row).",
                },
                "together_with": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "move_to_top only: more chart ids that go to the top with this "
                    "one, side by side in this order (one call, never one per chart).",
                },
            },
            "required": ["action"],  # close_gap with row needs no chart
        },
    },
    {
        "name": "propose_arrange",
        "description": (
            "Propose laying out EVERY chart of the open dashboard at once (or only the charts on the given tabs): the "
            "same width and height for all, per_row charts side by side in each row, in their current order; "
            "headings and text stay full width. One call does it all. Use it, never propose_layout steps, for: all "
            "charts the same size, N charts per row, stack them one after another at full width (per_row 1), tidy up "
            "or distribute the layout. Nothing changes until the user approves."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "per_row": {
                    "type": "integer",
                    "description": (
                        "Charts per row: 1 (full width), 2, 3 or 4. Leave out unless the user gives a size: "
                        "each tab keeps its most common width."
                    ),
                },
                "height": {
                    "type": "integer",
                    "description": "Height of every chart in grid rows (6 is usual). Leave out to keep the most common.",
                },
                "tabs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Names of the tabs to arrange. Leave out for every tab.",
                },
            },
        },
    },
]
