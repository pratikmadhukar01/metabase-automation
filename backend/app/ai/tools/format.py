"""Gemini tools for how a chart looks: number format (currency, percent, decimals, lakhs/crores), colour, values on
bars, axis titles, goal line; and a table's columns (hide, show, rename, order) and colour rules.
Each saves a proposal of kind "format" (app/changes/format.py): a list of exact settings, so Undo puts back only
those. The key names were taken from a chart formatted in Metabase 0.65's own editor."""

import difflib
import re
import uuid
from typing import Any

from app.ai.tools.colours import CSS
from app.ai.tools.context import Context, agrees
from app.changes.format import FIELD, changes_anything, column_key, get_path, op
from app.core.types import JsonDict, ToolResult
from app.integrations import metabase as m

COLORS = {  # names people say -> Metabase's own palette
    "blue": "#509EE3", "green": "#88BF4D", "red": "#EF8C8C", "orange": "#F2A86F", "yellow": "#F9D45C",
    "purple": "#A989C5", "teal": "#4CC5C0", "pink": "#F297C8", "grey": "#B8BBC3", "gray": "#B8BBC3",
    "dark blue": "#2D6BB3", "dark green": "#5A8F2E", "dark red": "#C24B4B", "black": "#4C5773", "brown": "#A7854B",
}  # fmt: skip
# Metabase also saves the colour picked in its editor by NAME ("color_name": "accent3") next to the hex, and the
# name wins when the chart is drawn (Metabase 0.65's code). So setting a colour removes the name, as Metabase's own
# picker does. Its default palette, for showing what a named colour looks like:
METABASE_NAMED = {
    "accent0": "#509EE3", "accent1": "#88BF4D", "accent2": "#A989C5", "accent3": "#EF8C8C", "accent4": "#F9D45C",
    "accent5": "#F2A86F", "accent6": "#98D9D9", "accent7": "#7172AD",
}  # fmt: skip
RULE_COLORS = {"red": "#ED6E6E", "green": "#84BB4C", "yellow": "#F9CF48", "orange": "#F2A86F", "blue": "#509EE3"}
UNITS = {  # scale, suffix: "12.5 L" for 12,50,000
    "lakhs": (0.00001, " L"), "crores": (0.0000001, " Cr"), "thousands": (0.001, "K"), "millions": (0.000001, "M"),
}  # fmt: skip
NUMBER_STYLES = ("currency", "percent", "number")
GRAPHS = ("bar", "line", "area", "combo", "row", "waterfall", "scatter")  # charts with axes
VALUE_CHARTS = ("bar", "line", "area", "combo", "waterfall")  # can print each value on the chart
GOAL_CHARTS = ("bar", "line", "area", "combo")
OPERATORS = {
    "<": "<", "less than": "<", "below": "<", "under": "<", ">": ">", "more than": ">", "greater than": ">",
    "above": ">", "over": ">", "<=": "<=", "at most": "<=", ">=": ">=", "at least": ">=", "=": "=", "equal to": "=",
    "is": "=", "!=": "!=", "not equal to": "!=", "is not": "!=",
}  # fmt: skip


# ---------------------------------------------------------------- reading the chart
def _chart(ctx: Context, chart_id: Any) -> JsonDict | str:
    if not str(chart_id).isdigit() or not ctx.owns_chart(int(chart_id)):
        return "That chart is not on one of the user's dashboards."
    return m.get_card(int(chart_id))


def drawn(ctx: Context, card: JsonDict) -> JsonDict:
    """The chart as the user sees it on the dashboard: when a tile set up in Metabase's visualizer draws it, that
    tile's type and settings (a chart saved as a table can be drawn as bars there). Else the chart itself."""
    dashboard_id = ctx.dashboard_of(card["id"])
    for dc in ctx.dashboard(dashboard_id).get("dashcards", []) if dashboard_id is not None else []:
        if dc.get("card_id") == card["id"] or (dc.get("card") or {}).get("id") == card["id"]:
            shown = as_drawn(dict(dc, card=card))
            if shown is not card:
                return shown
    return card


def _columns(card: JsonDict) -> list[JsonDict]:
    """[{name, label, number}] of the chart's result."""
    meta = card.get("result_metadata") or []
    if not meta:
        meta = [{"name": n} for n in m.run_card(card["id"])["columns"]]
    out = []
    for c in meta:
        t = str(c.get("effective_type") or c.get("base_type") or "")
        number = any(x in t for x in ("Integer", "Float", "Decimal", "Number")) or not t
        out.append({"name": c["name"], "label": c.get("display_name") or c["name"], "number": number})
    return out


def _metrics(card: JsonDict, cols: list[JsonDict]) -> list[str]:
    """The columns a chart measures (its bars, lines, slices or the number on a tile)."""
    vs = card.get(FIELD) or {}
    named = vs.get("graph.metrics") or ([vs["pie.metric"]] if vs.get("pie.metric") else [])
    names = [c["name"] for c in cols]
    found = [n for n in named if n in names]
    if found:
        return found
    numbers = [c["name"] for c in cols if c["number"]]
    if card.get("display") in GRAPHS + ("pie", "funnel") and len(cols) > 1 and numbers and numbers[0] == names[0]:
        numbers = numbers[1:]  # the first column is the category or the date, not a measure
    return numbers


CASES = {"upper": str.upper, "lower": str.lower, "title": str.title}
# not a title but the axis' own name ("X AXIS"), or a word for "whatever it shows": never written on a chart
_PLACEHOLDER = re.compile(
    r"^\s*(the\s+)?([xy][\s_-]*axis(\s+(title|label|name))?|default|title|label|none|n/?a)\s*$", re.I
)


def axis_titles(card: JsonDict) -> JsonDict:
    """{"x": title, "y": title} as the chart shows them now: its own title, or the one Metabase shows when none is
    set (the x column's name; the measure's name when there is one measure). None: hidden, or no title shown."""
    if card.get("display") not in GRAPHS:
        return {}
    vs = card.get(FIELD) or {}
    cols = _columns(card)
    labels = {c["name"]: str(c["label"]) for c in cols}
    measures = _metrics(card, cols)
    dims = [d for d in vs.get("graph.dimensions") or [] if d in labels] or [
        c["name"] for c in cols if c["name"] not in measures
    ][:1]
    shown = {"x": labels.get(dims[0]) if dims else None, "y": labels.get(measures[0]) if len(measures) == 1 else None}
    out: JsonDict = {}
    for axis in ("x", "y"):
        if vs.get(f"graph.{axis}_axis.labels_enabled") is False:
            out[axis] = None
        else:
            out[axis] = vs.get(f"graph.{axis}_axis.title_text") or shown[axis]
    return out


def _column(cols: list[JsonDict], given: Any) -> JsonDict | None:
    key = str(given or "").strip().lower()
    return next((c for c in cols if key in (c["name"].lower(), str(c["label"]).lower())), None)


def _which(card: JsonDict, cols: list[JsonDict], given: Any, choices: list[str], what: str) -> str | list[str]:
    """The columns a setting is for: the one named, else the chart's measure(s). An error text when unclear."""
    if given:
        col = _column(cols, given)
        if col is None:
            return f"This chart has no column '{given}'. Its columns: {', '.join(c['label'] for c in cols)}."
        return [col["name"]]
    if not choices:
        return f"This chart has no number column for {what}."
    if len(choices) > 1 and card.get("display") == "table":
        return f"Which column? This table has several number columns: {', '.join(choices)}."
    return choices


# ---------------------------------------------------------------- words for the preview
def number_words(fmt: JsonDict) -> str:
    """A column's number format in words ("₹, in lakhs (L), 1 decimal")."""
    parts = []
    style = fmt.get("number_style")
    if style == "currency":
        parts.append("₹" if fmt.get("currency", "INR") == "INR" else f"currency {fmt.get('currency')}")
    elif style == "percent":
        parts.append("percent")
    scale_suffix = next((u for u, (sc, sf) in UNITS.items() if fmt.get("scale") == sc), None)
    if scale_suffix:
        parts.append(f"in {scale_suffix}")
    elif fmt.get("suffix"):
        parts.append(f"ends with \"{fmt['suffix'].strip()}\"")
    if fmt.get("decimals") is not None:
        parts.append(f"{fmt['decimals']} decimal{'' if fmt['decimals'] == 1 else 's'}")
    if fmt.get("column_title"):
        parts.append(f"titled \"{fmt['column_title']}\"")
    return ", ".join(parts) or "plain number"


_SHARE = re.compile(r"\b(of (the )?(total|all|whole)|share|proportion|percentage of|percent of|% of)\b", re.I)


def share_error(card_id: int, columns: list[str], said: str) -> str | None:
    """A percent format only changes how numbers look: it never works out a share of the total (BUG-27: 96,478
    orders would read "96,478%"). A share of the total is refused, and so is a % sign on numbers that are no
    percent (above 100)."""
    big = [c for c in columns if (top := m.column_max(card_id, c)) is not None and top > 100]
    if _SHARE.search(said or "") or big:
        return (
            "A percent format cannot turn these numbers into a share of the total: it only changes how they look "
            f"({'the counts' if big else 'the values'} would just get a % sign, which is wrong). Tell the user so, "
            "and offer what works: a pie chart shows each part's share in percent, or a 100% stacked bar when the "
            "bars are split. Never set a percent format for this."
        )
    return None


def _number_format(
    card_id: int, column: str, now: JsonDict, style: str | None, currency: str | None, unit: str | None, decimals: Any
) -> JsonDict:
    """A column's new number settings. A "%" suffix (from a percent stored as 25, not 0.25) and a unit's scale and
    suffix are only replaced when the user asked about them."""
    want = dict(now)
    pct_sign = want.get("suffix") == "%"
    if style == "currency" or currency:
        want.update(number_style="currency", currency=str(currency or "INR").upper(), currency_style="symbol")
    elif style == "percent":
        for k in ("currency", "currency_style"):
            want.pop(k, None)
        top = m.column_max(card_id, column)
        if top is not None and top > 1.5:  # stored as 25 (not 0.25): add a % sign; Metabase's percent would x100
            want.update(number_style="decimal", suffix="%")
            pct_sign = False
        else:
            want["number_style"] = "percent"
    elif style == "number":
        for k in ("number_style", "currency", "currency_style"):
            want.pop(k, None)
    if style is not None and pct_sign:  # no longer a percent
        want.pop("suffix", None)
    if unit is not None:
        if want.get("suffix") != "%":
            want.pop("suffix", None)
        want.pop("scale", None)
        if str(unit).lower() in UNITS:
            want["scale"], want["suffix"] = UNITS[str(unit).lower()]
            if decimals is None and "decimals" not in want:
                want["decimals"] = 1  # 12.5 L, not 12.4999 L
    if decimals is not None:
        want["decimals"] = int(decimals)
    return want


def _tile_ops(ctx: Context, card: JsonDict, ops: list[JsonDict]) -> list[JsonDict]:
    """The same change for each tile on the dashboard that shows this chart with its own settings (set up in
    Metabase's visualizer: they win over the chart's). The tile names columns COLUMN_1, COLUMN_2 ...: each column
    of this chart in a path is renamed to the tile's name for it."""
    dashboard_id = ctx.dashboard_of(card["id"])
    if dashboard_id is None:
        return []
    source, tiles = f"card:{card['id']}", []
    for dc in ctx.dashboard(dashboard_id).get("dashcards", []):
        tvs = dc.get(FIELD) or {}
        viz = tvs.get("visualization")
        if not isinstance(viz, dict) or not isinstance(viz.get("columnValuesMapping"), dict):
            continue
        names: dict[str, str] = {}  # this chart's column -> the tile's column
        for tile_col, refs in viz["columnValuesMapping"].items():
            for ref in refs if isinstance(refs, list) else []:
                if isinstance(ref, dict) and ref.get("sourceId") == source and ref.get("originalName"):
                    names.setdefault(str(ref["originalName"]), str(tile_col))
        if not names:
            continue  # a visualizer tile made from other charts

        def rename(key: str) -> str:
            if key in names:
                return names[key]
            col = next((c for c in names if key == column_key(c)), None)
            return column_key(names[col]) if col else key

        tile_ops = []
        for o in ops:
            path = ["visualization", "settings"] + [rename(str(k)) for k in o["path"]]
            tile_ops.append(op(tvs, path, o["new"]) if o["set"] else op(tvs, path))
            if path[-1] == "color" and isinstance(get_path(tvs, [*path[:-1], "color_name"]), str):
                tile_ops.append(op(tvs, [*path[:-1], "color_name"]))  # the tile's own colour name would win
        if changes_anything(tile_ops):
            tiles.append({"dashboard_id": dashboard_id, "dashcard_id": dc["id"], "ops": tile_ops})
    return tiles


def _save(
    ctx: Context,
    card: JsonDict,
    ops: list[JsonDict],
    lines: list[tuple[str, str, str]],
    warnings: list[str] | None = None,
) -> ToolResult:
    tiles = _tile_ops(ctx, card, ops)
    if not changes_anything(ops) and not tiles:
        return {"error": "The chart already looks like that: " + "; ".join(f"{w}: {b}" for w, b, _ in lines) + "."}
    pid = uuid.uuid4().hex[:8]
    old = "; ".join(f"{what}: {before}" for what, before, _ in lines)
    new = "; ".join(f"{what}: {after}" for what, _, after in lines)
    if tiles:
        dash = ctx.dashboard(int(tiles[0]["dashboard_id"]))
        mine = [dc for dc in dash.get("dashcards", []) if dc.get("card_id") == card["id"]]
        if all(dc.get("id") in {t["dashcard_id"] for t in tiles} for dc in mine):  # no tile shows it as saved
            new += " (on the dashboard tile that draws this chart)"
        else:
            new += f" (also on {len(tiles)} more tile of this chart on the dashboard)"
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "format",
        "chart_id": card["id"],
        "field": FIELD,
        "dashboard_id": ctx.dashboard_of(card["id"]),
        "chart_name": card.get("name"),
        "ops": ops,
        "tiles": tiles,
        "old": old,
        "new": new,
        "warnings": warnings or [],
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "chart_id": card["id"],
        "from": old,
        "to": new,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


def propose_tile_display(ctx: Context, card: JsonDict, new_display: str) -> ToolResult | None:
    """A chart type change for a chart that a visualizer tile draws with its own type: the tile decides what the
    dashboard shows, so the tile's type is changed (with the same checks, backup and Undo as its other settings).
    None when no tile draws this chart with its own type (then the chart's own type is the one to change)."""
    dashboard_id = ctx.dashboard_of(card["id"])
    tiles, before = [], None
    for dc in ctx.dashboard(dashboard_id).get("dashcards", []) if dashboard_id is not None else []:
        if (dc.get("card") or {}).get("id") != card["id"] and dc.get("card_id") != card["id"]:
            continue
        tvs = dc.get(FIELD) or {}
        viz = tvs.get("visualization")
        if not isinstance(viz, dict) or not viz.get("display"):
            continue
        before = before or str(viz["display"])
        o = op(tvs, ["visualization", "display"], new_display)
        if changes_anything([o]):
            tiles.append({"dashboard_id": dashboard_id, "dashcard_id": dc["id"], "ops": [o]})
    if before is None:
        return None
    if not tiles:
        return {"error": f"The dashboard already draws this chart as a {new_display}."}
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid, "user_id": ctx.user_id, "kind": "format", "chart_id": card["id"], "field": FIELD,
        "dashboard_id": dashboard_id, "chart_name": card.get("name"), "ops": [], "tiles": tiles,
        "old": f"chart type on the dashboard: {before}", "new": f"chart type on the dashboard: {new_display}",
        "warnings": [], "status": "pending",
    }  # fmt: skip
    return {"status": "proposal_saved", "proposal_id": pid, "chart_id": card["id"], "from": before,
            "to": new_display, "note": "Nothing has changed. Waiting for the user to approve."}  # fmt: skip


def _color(given: Any, palette: dict[str, str]) -> str | None:
    """A colour's #hex: a #hex as it is, a name from the palette (Metabase's own shades), else any CSS colour name
    ("white", "navy", "light blue")."""
    key = re.sub(r"\s+", " ", str(given or "").strip().lower())
    if key.startswith("#") and len(key) in (4, 7) and all(ch in "0123456789abcdef" for ch in key[1:]):
        return key.upper()
    return palette.get(key) or (CSS.get(key.replace(" ", "")) if palette is COLORS else None)


_COLOUR_WORDS = sorted(
    {*COLORS, *CSS, *(n.replace("light", "light ").replace("dark", "dark ") for n in CSS)}, key=len, reverse=True
)
_COLOUR_SAID = re.compile(r"#[0-9a-f]{6}\b|#[0-9a-f]{3}\b|\b(" + "|".join(map(re.escape, _COLOUR_WORDS)) + r")\b", re.I)
# the user leaves the colour to the assistant: "or any other", "you choose", "any colour"
_ANY_COLOUR = re.compile(
    r"\b(any (other|colou?r)|you (choose|pick|decide)|your choice|up to you|whatever( colou?r)?|anything)\b", re.I
)


def colours_said(text: str) -> list[str]:
    """Colour names and #hex codes in the text, in order, once each."""
    return list(dict.fromkeys(m_.group(0).lower() for m_ in _COLOUR_SAID.finditer(text or "")))


# ---------------------------------------------------------------- the tools
INDIAN_UNITS = ("lakhs", "crores")
_INDIAN_WORDS = re.compile(r"\b(lakhs?|lacs?|crores?|cr|inr|rupees?|rs\.?)\b|₹", re.I)


def indian_asked(heard: str, currency: Any, vs: JsonDict, which: list[str]) -> bool:
    """The user said lakhs/crores/rupees, or the amounts are (or become) INR."""
    if _INDIAN_WORDS.search(heard or ""):
        return True
    if str(currency or "").upper() == "INR":
        return True
    found = [get_path(vs, ["column_settings", column_key(n)]) for n in which]
    return any(isinstance(f, dict) and str(f.get("currency") or "").upper() == "INR" for f in found)


def propose_chart_format(
    ctx: Context, chart_id: Any = None, column: str | None = None, number_style: str | None = None,
    currency: str | None = None, decimals: Any = None, unit: str | None = None, color: str | None = None,
    show_values: Any = None, x_axis_title: str | None = None, y_axis_title: str | None = None,
    goal_value: Any = None, goal_label: str | None = None, remove_goal: Any = None, colors: list[Any] | None = None,
    x_axis_case: str | None = None, y_axis_case: str | None = None, stacked: str | None = None,
    prefix: str | None = None, suffix: str | None = None, pie_percent: str | None = None, pie_total: Any = None,
) -> ToolResult:  # fmt: skip
    """Number format, colour, values on the chart, axis titles, goal line and stacking of ONE chart."""
    card = _chart(ctx, chart_id)
    if isinstance(card, str):
        return {"error": card}
    seen = drawn(ctx, card)  # what is allowed and what it shows now: as drawn on the dashboard
    display = seen.get("display")
    seen_vs: JsonDict = seen.get(FIELD) or {}
    vs: JsonDict = card.get(FIELD) or {}
    cols = _columns(card)
    measures = _metrics(card, cols)
    ops: list[JsonDict] = []
    lines: list[tuple[str, str, str]] = []
    warnings: list[str] = []
    asked = False

    def scale(fmt: Any) -> float:
        return float(fmt.get("scale") or 1) if isinstance(fmt, dict) else 1.0

    # Metabase draws the goal line in the numbers as SHOWN (in lakhs when the measure is in lakhs): kept in step below
    goal_key = ["column_settings", column_key(measures[0]), "scale"] if measures else None
    scale_before = scale(get_path(vs, goal_key[:2])) if goal_key else 1.0
    scale_after = scale_before

    # number format of one column (or the chart's measures)
    if any(x is not None for x in (number_style, currency, decimals, unit)):
        asked = True
        which = _which(card, cols, column, measures, "a number format")
        if isinstance(which, str):
            return {"error": which}
        style = str(number_style).lower() if number_style else None
        if style is not None and style not in NUMBER_STYLES:
            return {"error": f"number_style must be one of: {', '.join(NUMBER_STYLES)}."}
        if unit is not None and str(unit).lower() not in (*UNITS, "none"):
            return {"error": f"unit must be one of: {', '.join(UNITS)}, none."}
        if decimals is not None and (not str(decimals).isdigit() or int(decimals) > 6):
            return {"error": "decimals must be a whole number from 0 to 6."}
        if currency and len(str(currency)) != 3:
            return {"error": "currency must be a 3-letter code like INR or USD."}
        if ctx.said and str(unit or "").lower() in INDIAN_UNITS and not indian_asked(ctx.heard(), currency, vs, which):
            return {
                "error": (  # live (Q24 "make this dashboard look better"): Brazilian data shown "in lakhs"
                    "Lakhs and crores are Indian units: use them only when the user asks for them or the amounts are "
                    "in rupees (INR). Use thousands or millions instead, or leave unit out."
                )
            }
        if style == "percent":
            err = share_error(card["id"], which, ctx.said)
            if err:
                return {"error": err}
        for name in which:
            key = ["column_settings", column_key(name)]
            now: JsonDict = dict(get_path(vs, key) or {}) if isinstance(get_path(vs, key), dict) else {}
            want = _number_format(card["id"], name, now, style, currency, unit, decimals)
            for k in sorted(set(now) | set(want)):
                if now.get(k) != want.get(k):
                    ops.append(op(vs, key + [k], want[k]) if k in want else op(vs, key + [k]))
            label = next(c["label"] for c in cols if c["name"] == name)
            lines.append((f"{label} numbers", number_words(now), number_words(want)))
            if measures and name == measures[0]:
                scale_after = scale(want)
            if want.get("scale") and want.get("scale") != now.get("scale"):
                top = m.column_max(card["id"], name)
                if top is not None and 0 < top * want["scale"] < 0.05:
                    warnings.append(
                        f"{label} values are small for this unit: the largest ({top:,.0f}) would show as about 0"
                        f"{want.get('suffix', '')}. A smaller unit or plain numbers may read better."
                    )

    if color is not None or colors:
        asked = True
        problem = _color_ops(ctx, card, vs, cols, color, colors, ops, lines, warnings)
        if problem:
            return {"error": problem}

    if show_values is not None:
        asked = True
        if display not in VALUE_CHARTS:
            return {"error": f"Values can be shown on bar, line, area, combo and waterfall charts, not on a {display}."}
        on = str(show_values).lower() in ("true", "1", "yes")
        if bool(vs.get("graph.show_values")) != on or bool(seen_vs.get("graph.show_values")) != on:
            ops.append(op(vs, ["graph.show_values"], on))  # not saved means hidden; a tile drawing it gets it too
        lines.append(
            (
                "values on the chart",
                "shown" if seen_vs.get("graph.show_values") else "hidden",
                "shown" if on else "hidden",
            )
        )

    if prefix is not None or suffix is not None:  # BUG-34: "cannot add a suffix" on a number tile
        asked = True
        which = _which(card, cols, column, measures, "a prefix or suffix")
        if isinstance(which, str):
            return {"error": which}
        for name in which:
            key = ["column_settings", column_key(name)]
            now = dict(get_path(vs, key) or {}) if isinstance(get_path(vs, key), dict) else {}
            for k, v in (("prefix", prefix), ("suffix", suffix)):
                if v is None:
                    continue
                v = str(v)[:20]
                if (now.get(k) or "") != v:
                    ops.append(op(vs, key + [k], v) if v else op(vs, key + [k]))
                label = next(c["label"] for c in cols if c["name"] == name)
                lines.append((f"{label} {k}", repr(now.get(k) or "none"), repr(v or "none")))

    if pie_percent is not None or pie_total is not None:
        asked = True
        if display != "pie":
            return {"error": f"Percentages and the total in the middle are pie settings; this is a {display}."}
        if pie_percent is not None:
            shown_as = PIE_PERCENT.get(str(pie_percent).lower())
            if shown_as is None:
                return {"error": f"pie_percent must be one of: {', '.join(PIE_PERCENT)}."}
            had = seen_vs.get("pie.percent_visibility") or "legend"
            if had != shown_as:
                ops.append(op(vs, ["pie.percent_visibility"], shown_as))
            lines.append(("percentages", PIE_PERCENT_WORDS[had], PIE_PERCENT_WORDS[shown_as]))
        if pie_total is not None:
            on = str(pie_total).lower() in ("true", "1", "yes")
            had_total = seen_vs.get("pie.show_total", True) is not False
            if had_total != on:
                ops.append(op(vs, ["pie.show_total"], on))
            lines.append(("total in the middle", "shown" if had_total else "hidden", "shown" if on else "hidden"))

    if stacked not in (None, ""):
        asked = True
        problem = _stack_ops(card, display, vs, seen_vs, cols, measures, str(stacked), ops, lines)
        if problem:
            return {"error": problem}

    shown = (
        axis_titles(seen) if any(x is not None for x in (x_axis_title, y_axis_title, x_axis_case, y_axis_case)) else {}
    )
    for axis, title, case in (("x", x_axis_title, x_axis_case), ("y", y_axis_title, y_axis_case)):
        if title is None and not case:
            continue
        asked = True
        if display not in GRAPHS:
            return {"error": f"A {display} chart has no axes."}
        if case and str(case).lower() not in CASES:
            return {"error": f"{axis}_axis_case must be one of: {', '.join(CASES)}."}
        if title is not None and _PLACEHOLDER.match(str(title)):
            return {"error": (
                f'"{title}" is not a title. The {axis} axis now shows {_quoted(shown.get(axis))}. To change its letter case '
                f"use {axis}_axis_case (upper, lower, title); for a new title ask the user what it should say."
            )}  # fmt: skip
        own = seen_vs.get(f"graph.{axis}_axis.title_text")
        hidden = seen_vs.get(f"graph.{axis}_axis.labels_enabled") is False
        before = "hidden" if hidden else str(own) if own else f"default ({_quoted(shown.get(axis))})"
        if title is None:  # a case change of the title it shows now, worked out here (never guessed by the model)
            base = shown.get(axis)
            if not base:
                if (x_axis_case and y_axis_case) and not shown.get("y" if axis == "x" else "x"):
                    return {"error": "This chart shows no axis titles, so there is nothing to change the case of."}
                continue  # this axis shows no title: nothing to change; the other axis still is
            title = base
        text = str(title).strip()[:80]
        if case:
            text = CASES[str(case).lower()](text)
        if text:
            ops.append(op(vs, [f"graph.{axis}_axis.title_text"], text))
            ops.append(op(vs, [f"graph.{axis}_axis.labels_enabled"], True))
        else:  # "" hides the axis title
            ops.append(op(vs, [f"graph.{axis}_axis.labels_enabled"], False))
        lines.append((f"{axis.upper()} axis title", str(before), f'"{text}"' if text else "hidden"))

    if goal_value is not None or remove_goal:
        asked = True
        if display not in GOAL_CHARTS:
            return {"error": f"A goal line can be drawn on bar, line, area and combo charts, not on a {display}."}
        had = (
            f"at {_full(vs.get('graph.goal_value'), scale_before)} ({vs.get('graph.goal_label') or 'Goal'})"
            if vs.get("graph.show_goal")
            else "none"
        )
        if str(remove_goal).lower() in ("true", "1", "yes"):
            if vs.get("graph.show_goal"):
                ops.append(op(vs, ["graph.show_goal"], False))
            lines.append(("goal line", had, "none"))
        else:
            try:
                value = float(str(goal_value).replace(",", ""))
            except ValueError:
                return {"error": "goal_value must be a number, e.g. 500000 (not 5 L)."}
            label = str(goal_label or vs.get("graph.goal_label") or "Goal").strip()[:40]
            ops += [op(vs, ["graph.show_goal"], True), op(vs, ["graph.goal_value"], _shown(value, scale_after)),
                    op(vs, ["graph.goal_label"], label)]  # fmt: skip
            lines.append(("goal line", had, f"at {_full(_shown(value, scale_after), scale_after)} ({label})"))
    elif vs.get("graph.show_goal") and vs.get("graph.goal_value") is not None and scale_after != scale_before:
        # the unit changed: the goal stays at the same amount
        full = float(vs["graph.goal_value"]) / scale_before
        ops.append(op(vs, ["graph.goal_value"], _shown(full, scale_after)))
        lines.append(("goal line", f"at {_full(vs['graph.goal_value'], scale_before)}", "same amount, in the new unit"))

    if not asked:
        return {
            "error": "Say what to change: number_style, decimals, unit, prefix, suffix, color, show_values, axis "
            "titles, a goal, stacked, or a pie's percentages and total."
        }
    return _save(ctx, card, ops, lines, warnings)


PIE_PERCENT = {"legend": "legend", "inside": "inside", "on the slices": "inside", "both": "both", "off": "off",
               "none": "off", "hidden": "off"}  # fmt: skip
PIE_PERCENT_WORDS = {"legend": "shown next to the names", "inside": "shown on the slices", "both": "shown on the "
                     "slices and next to the names", "off": "hidden"}  # fmt: skip


def look_now(card: JsonDict) -> list[str]:
    """What the chart shows now, Metabase's defaults included, so the AI never says it cannot do what it already
    does (BUG-34: "the pie cannot show percentages" when it did, as a donut with the total in the middle)."""
    vs: JsonDict = card.get(FIELD) or {}
    display = card.get("display")
    out: list[str] = []
    if display == "pie":
        out.append("a donut (Metabase pies have a hole in the middle)")
        if vs.get("pie.show_total", True) is not False:
            out.append("the total in the middle")
        out.append("percentages " + PIE_PERCENT_WORDS[vs.get("pie.percent_visibility") or "legend"])
    if display in GRAPHS and vs.get("stackable.stack_type"):
        out.append(f"bars {STACK_WORDS.get(vs['stackable.stack_type'], 'stacked')}")
    if vs.get("graph.show_values"):
        out.append("each value printed on the chart")
    for col, fmt in (vs.get("column_settings") or {}).items():
        if isinstance(fmt, dict):
            name = col.split('"')[1] if '"' in col else col
            for k in ("prefix", "suffix"):
                if fmt.get(k):
                    out.append(f'{name} numbers with {k} "{fmt[k]}"')
    return out


STACK_CHARTS = ("bar", "area", "row")
STACK_TYPES = {"stacked": "stacked", "stack": "stacked", "on top": "stacked", "100%": "normalized",
               "percent": "normalized", "normalized": "normalized", "none": None, "side by side": None, "off": None}  # fmt: skip
STACK_WORDS = {"stacked": "stacked", "normalized": "stacked to 100%", None: "side by side"}


def _stack_ops(card: JsonDict, display: Any, vs: JsonDict, seen_vs: JsonDict, cols: list[JsonDict],
               measures: list[str], stacked: str, ops: list[JsonDict],
               lines: list[tuple[str, str, str]]) -> str | None:  # fmt: skip
    """Bars (or areas) stacked on top of each other: possible when the chart draws two or more series, either two
    measures or a second split. BUG-14: asked to stack, the AI offered "values shown" instead, as stacking was not
    a tool. A one-series chart has nothing to stack: the data would have to change, so that is the user's call."""
    want = STACK_TYPES.get(stacked.strip().lower(), "?")
    if want == "?":
        return "stacked must be stacked, 100% or none."
    if display not in STACK_CHARTS:
        return f"Only bar, row and area charts can be stacked, not a {display} chart. Say so; another type is the user's call."
    dims = [n for n in (seen_vs.get("graph.dimensions") or vs.get("graph.dimensions") or []) if n]
    if not dims:
        dims = [c["name"] for c in cols if c["name"] not in measures]
    if len(measures) < 2 and len(dims) < 2:
        return (
            f'"{card.get("name")}" draws one series ({", ".join(measures) or "one measure"} by '
            f'{", ".join(dims) or "one column"}), '
            "so there is nothing to stack. Stacking needs a second split (for example by segment or status) or a "
            "second measure, which changes the chart's data: tell the user and ASK which split they want before "
            "proposing it. Never offer a different change in its place."
        )
    now = vs.get("stackable.stack_type")
    if now != want:
        ops.append(op(vs, ["stackable.stack_type"], want) if want else op(vs, ["stackable.stack_type"]))
    lines.append(("bars", STACK_WORDS.get(now, "side by side"), STACK_WORDS[want]))
    return None


SERIES_CHARTS = ("bar", "line", "area", "combo", "row", "scatter")  # a colour per series (a measure, or a split value)
WATERFALL_PARTS = {  # words people use -> Metabase's setting
    "increase": "waterfall.increase_color", "up": "waterfall.increase_color", "rise": "waterfall.increase_color",
    "positive": "waterfall.increase_color", "decrease": "waterfall.decrease_color", "down": "waterfall.decrease_color",
    "fall": "waterfall.decrease_color", "negative": "waterfall.decrease_color", "total": "waterfall.total_color",
}  # fmt: skip
WATERFALL_KEYS = ("waterfall.increase_color", "waterfall.decrease_color", "waterfall.total_color")
_NO_COLOURS = {
    "table": "A table has no chart colours: colour its cells or rows by a rule instead (propose_highlight).",
    "funnel": "Metabase does not let a funnel's colours be chosen.",
    "map": "Metabase does not let a map's colours be chosen here.",
}


def _quoted(title: Any) -> str:
    return f'"{title}"' if title else "no title"


def _color_name(hex_color: Any) -> str:
    if not isinstance(hex_color, str):
        return "default"
    return next((n for n, h in [*COLORS.items(), *CSS.items()] if h.lower() == hex_color.lower()), hex_color)


# "same colour as the first two", "match the pie": the colour is copied from a chart already on the dashboard
_SAME = re.compile(r"\b(same|match|matching|like the|like that|similar|copy)\b", re.I)


def shown_colour(entry: JsonDict) -> str:
    """The colour Metabase draws for a {"color", "color_name"} entry: the name wins when it is set."""
    name = entry.get("color_name")
    if name:
        return METABASE_NAMED.get(str(name), f"Metabase {name}")
    return str(entry.get("color"))


def chart_colours(card: JsonDict) -> list[tuple[str, str]]:
    """[(what, colour as drawn)] set on a chart, every kind: series, pie slices, waterfall parts, progress bar,
    colour ranges of a number tile or gauge, and table colour rules."""
    vs: JsonDict = card.get(FIELD) or {}
    out = [(str(n), shown_colour(x)) for n, x in (vs.get("series_settings") or {}).items()
           if isinstance(x, dict) and (x.get("color") or x.get("color_name"))]  # fmt: skip
    out += [(f"{k} slice", str(v)) for k, v in (vs.get("pie.colors") or {}).items() if v]
    out += [(f"{r.get('key')} slice", shown_colour(r)) for r in vs.get("pie.rows") or []
            if isinstance(r, dict) and r.get("color") and r.get("defaultColor") is False]  # fmt: skip
    out += [(k.split(".")[1].replace("_color", ""), str(vs[k])) for k in WATERFALL_KEYS if vs.get(k)]
    if vs.get("progress.color"):
        out.append(("bar", str(vs["progress.color"])))
    for key in ("scalar.segments", "gauge.segments", "table.column_formatting"):
        out += [("range" if "segments" in key else "rule", str(x["color"])) for x in vs.get(key) or []
                if isinstance(x, dict) and x.get("color")]  # fmt: skip
    return out


def as_drawn(dc: JsonDict) -> JsonDict:
    """The chart as this tile draws it: a visualizer tile's own type and settings (its COLUMN_n named back to the
    chart's columns) instead of the chart's. Other tiles: the chart itself."""
    card: JsonDict = dc.get("card") or {}
    viz = (dc.get(FIELD) or {}).get("visualization")
    if not isinstance(viz, dict) or not isinstance(viz.get("settings"), dict):
        return card
    if viz.get("display"):  # a chart saved as a table can be drawn as bars on the dashboard
        card = dict(card, display=viz["display"])
    back = {
        str(col): str(refs[0]["originalName"])
        for col, refs in (viz.get("columnValuesMapping") or {}).items()
        if isinstance(refs, list) and refs and isinstance(refs[0], dict) and refs[0].get("originalName")
    }
    settings = dict(viz["settings"])
    for key in ("graph.dimensions", "graph.metrics"):  # COLUMN_2 -> revenue
        if isinstance(settings.get(key), list):
            settings[key] = [back.get(str(k), k) for k in settings[key]]
    if isinstance(settings.get("series_settings"), dict):
        settings["series_settings"] = {back.get(k, k): v for k, v in settings["series_settings"].items()}
    return dict(card, **{FIELD: settings})


def _colour_word(hexcode: str) -> str:
    return next((n for n, h in COLORS.items() if h.upper() == hexcode.upper()), hexcode)


DEFAULT_COLOUR = {"default", "none", "reset", "original", "auto", "automatic", "no colour", "no color"}
_RESET_ASK = re.compile(
    r"\b(undo|revert|reset|default|original|back|remove|clear|take (it )?off|get rid|no (colou?r)|as (it was|before))\b",
    re.I,
)


def _said_colours(ctx: Context, wanted: list[str], dashboard_id: int | None = None) -> str | None:
    """Colours come from the user, never from Gemini. Each must be one the user said (now or just before), one the
    assistant offered that the user just agreed to ("Shall I make them red?" - "yes"), or, when the user asks for
    the same colour as another chart, a colour already on a chart of this dashboard."""
    if not ctx.said:
        return None  # outside a chat (approve, dev tools)
    heard = f"{ctx.said} {ctx.last_ask}".lower()
    if agrees(ctx.said):
        heard += " " + ctx.last_reply.lower()
    on_dashboard: dict[str, str] = {}  # colour -> "chart name (what)"
    if dashboard_id is not None and (_SAME.search(ctx.said) or _SAME.search(ctx.last_ask)):
        for dc in ctx.dashboard(dashboard_id).get("dashcards", []):
            card = dc.get("card") or {}
            for what, colour in chart_colours(as_drawn(dc)):
                on_dashboard.setdefault(colour.upper(), f'"{card.get("name")}" ({what})')

    said = colours_said(heard)
    said_hex = {_color(w, COLORS) for w in said}

    def ok(w: str) -> bool:
        hexcode = _color(w, COLORS)
        return (
            str(w).strip().lower() in said
            or (hexcode is not None and hexcode in said_hex)
            or (hexcode is not None and hexcode.upper() in on_dashboard)
        )

    if all(ok(w) for w in wanted) or (_ANY_COLOUR.search(f"{ctx.said} {ctx.last_ask}") and said):
        return None
    odd = [w for w in wanted if not ok(w) and _color(w, COLORS) is not None]
    if odd and len(odd) == len([w for w in wanted if not ok(w)]):  # "bottle green" -> a hex: no list knows every name
        from app.ai import judge

        verdict = judge.ask(ctx, (
            f'The user said: "{ctx.said}" (before that: "{ctx.last_ask}"). The assistant will use the colours '
            f"{', '.join(odd)}. Is each code a fair colour for one the user named, in any wording (e.g. 'bottle "
            "green' as #006A4E)? It is not theirs only when they named no such colour. Answer "
            '{"theirs": true} or {"theirs": false}.'
        ))  # fmt: skip
        if verdict is not None and verdict.get("theirs") is True:
            return None
    if _SAME.search(ctx.said) or _SAME.search(ctx.last_ask):
        found = "; ".join(f"{where}: {_colour_word(c)}" for c, where in on_dashboard.items())
        return "The user wants the same colour as another chart. Use that chart's exact colour" + (
            f" (colours on this dashboard: {found})." if found else ": none of its charts has a colour set, so ask."
        )
    if said:  # they did say colours: name the ones swapped in, so the model uses theirs
        wrong = ", ".join(f'"{w}"' for w in wanted if not ok(w))
        return (
            f"The user did not say {wrong}. The colours they said: {', '.join(said)}. Use exactly those, matched "
            "to what they said each is for (any colour name or #hex works, white and black included)."
        )
    return (
        "The user has not said which colour (or which charts). Do not choose for them: ask which charts and "
        "which colours, then propose."
    )


def _match(name: Any, keys: list[str]) -> str | None:
    """The series or slice meant: the same name, else the first that holds it, else the one spelled nearly the same
    ("cancelled" for "canceled") when only one is that close."""
    key = str(name or "").strip().lower()
    found = next((k for k in keys if k.lower() == key), None) or next(
        (k for k in keys if key and key in k.lower()), None
    )
    if found is None and key:
        lowered = {k.lower(): k for k in keys}
        close = difflib.get_close_matches(key, list(lowered), n=2, cutoff=0.75)
        found = lowered[close[0]] if len(close) == 1 else None
    return found


def _split_by(card: JsonDict, cols: list[JsonDict]) -> str | None:
    """The column a bar/line chart is split by (each of its values is a series), or None."""
    vs = card.get(FIELD) or {}
    dims = vs.get("graph.dimensions")
    if isinstance(dims, list):
        return dims[1] if len(dims) > 1 else None
    labels = [c["name"] for c in cols if not c["number"]]
    return labels[1] if len(labels) > 1 else None


def _color_ops(
    ctx: Context, card: JsonDict, vs: JsonDict, cols: list[JsonDict], color: Any, colors: list[Any] | None,
    ops: list[JsonDict], lines: list[tuple[str, str, str]], warnings: list[str],
) -> str | None:  # fmt: skip
    """Colours for any kind of chart: one colour for the whole chart (color), or one per series, slice or part
    (colors: [{"name": "UPI", "color": "blue"}]). Adds ops and preview lines; returns an error text instead."""
    display = str(drawn(ctx, card).get("display"))
    pairs: list[tuple[str, str]] = []
    for item in colors or []:
        if not isinstance(item, dict) or not item.get("name") or not item.get("color"):
            return 'Each colour must be like {"name": "UPI", "color": "blue"}.'
        pairs.append((str(item["name"]), str(item["color"])))
    asked = [c for _, c in pairs] + ([str(color)] if color is not None else [])
    reset = {c for c in asked if c.strip().lower() in DEFAULT_COLOUR}  # back to Metabase's own colour
    if reset and ctx.said and not _RESET_ASK.search(f"{ctx.said} {ctx.last_ask}"):  # (outside a chat: no check)
        return "The user did not ask for the default colour. Use the colours they said, or ask."
    unheard = _said_colours(ctx, [c for c in asked if c not in reset], ctx.dashboard_of(card["id"]))
    if unheard:
        return unheard
    hexes = {c: None if c in reset else _color(c, COLORS) for c in asked}
    bad = [c for c, h in hexes.items() if h is None and c not in reset]
    if bad:
        return f"Unknown colour '{bad[0]}'. Use a colour name (blue, white, navy, light green ...) or a #hex code."

    if display in _NO_COLOURS:
        return _NO_COLOURS[display]

    def change(path: list[str], new: str | None, what: str) -> None:
        """new None: the setting is removed, so Metabase draws its own colour (BUG-48: undo a colour change)."""
        before = get_path(vs, path)
        named = path[-1] == "color" and isinstance(get_path(vs, [*path[:-1], "color_name"]), str)
        shown = shown_colour(get_path(vs, path[:-1])) if named else before
        ops.append(op(vs, path, new) if new is not None else op(vs, path))  # kept even when already so: a
        if named:  # the name would win over the new colour: remove it (Undo puts it back)
            ops.append(op(vs, [*path[:-1], "color_name"]))
        lines.append((what, _color_name(shown), _color_name(new)))

    if display in SERIES_CHARTS:
        split = _split_by(card, cols)
        keys = m.column_values(card["id"], split) if split else _metrics(card, cols)
        if not keys:
            return "This chart has no series to colour."
        targets: dict[str, str | None] = {}
        if color is not None:
            targets = {k: hexes[str(color)] for k in keys}
            if len(keys) > 1:
                warnings.append(
                    f"Every series ({', '.join(keys[:6])}) gets the same colour, so they cannot be told apart. "
                    "A colour per series may read better."
                )
        for name, c in pairs:
            key = _match(name, keys)
            if key is None:
                return f"This chart has no series '{name}'. Its series: {', '.join(keys)}."
            targets[key] = hexes[c]
        for key, hex_color in targets.items():
            change(["series_settings", key, "color"], hex_color, f"{key} colour" if len(keys) > 1 else "colour")
        return None

    if display == "pie":
        dim = vs.get("pie.dimension") or next((c["name"] for c in cols if not c["number"]), None)
        dim = dim[0] if isinstance(dim, list) and dim else dim
        slices = m.column_values(card["id"], str(dim)) if dim else []
        if color is not None and not pairs:
            return (
                "A pie needs a different colour for each slice. Ask which slice gets which colour. "
                f"Its slices: {', '.join(slices)}."
            )
        rows = [dict(r) for r in vs.get("pie.rows") or [] if isinstance(r, dict)]
        metric = vs.get("pie.metric") or next((c["name"] for c in cols if c["number"]), None)
        metric = metric[0] if isinstance(metric, list) and metric else metric
        limit = vs.get("pie.slice_threshold")
        limit = float(limit) if isinstance(limit, (int, float)) and not isinstance(limit, bool) else 2.5  # Metabase's
        try:
            hidden = m.small_slices(card["id"], str(dim), str(metric), limit) if dim and metric and pairs else set()
        except m.MetabaseError:
            hidden = set()
        for name, c in pairs:
            key = _match(name, slices)
            if key is None:
                return f"This pie has no slice '{name}'. Its slices: {', '.join(slices)}."
            change(["pie.colors", key], hexes[c], f"{key} slice colour")
            if key in hidden:  # BUG-33: a colour nobody would see
                warnings.append(
                    f'"{key}" is under {limit:g}% of the total, so the pie groups it into "Other" and its colour does '
                    "not show. It shows when its share grows, or when the pie stops grouping small slices."
                )
            for r in rows:  # colours saved in pie.rows win over pie.colors: keep them in step
                if str(r.get("key")) == key:
                    r.update(color=hexes[c], defaultColor=False) if hexes[c] else r.update(defaultColor=True)
                    r.pop("color_name", None)  # a saved name would win over the new colour
        if rows and rows != vs.get("pie.rows"):
            ops.append(op(vs, ["pie.rows"], rows))
        return None

    if display == "waterfall":
        if color is not None and not pairs:
            return "A waterfall has three colours: increase, decrease and total. Ask which one."
        for name, c in pairs:
            key = WATERFALL_PARTS.get(name.strip().lower())
            if key is None:
                return "A waterfall's colours are increase, decrease and total."
            change([key], hexes[c], key.split(".")[1].replace("_color", "") + " colour")
        return None

    if display == "progress":
        if pairs or color is None:
            return "A progress bar has one colour."
        change(["progress.color"], hexes[str(color)], "colour")
        return None

    if display in ("gauge", "scalar", "smartscalar"):
        key = "gauge.segments" if display == "gauge" else "scalar.segments"
        segments = [dict(x) for x in vs.get(key) or [] if isinstance(x, dict)]
        if display != "gauge" and color is not None and not pairs and hexes[str(color)] is None:  # default again
            ops.append(op(vs, [key]))
            lines.append(("number colour", "set", "default"))
            return None
        if display != "gauge" and color is not None and not pairs:  # the number in one colour, whatever its value
            new = [{"min": None, "max": None, "color": hexes[str(color)], "label": ""}]
            ops.append(op(vs, [key], new))
            lines.append(("number colour", "by rule" if segments else "default", _color_name(hexes[str(color)])))
            return None
        if not segments:
            return (
                "This chart has no colour ranges yet. To colour the number by its value, use propose_highlight "
                "(e.g. red below 1 lakh)."
                if display != "gauge"
                else "This gauge has no ranges to colour."
            )
        names = [str(x.get("label") or f"{x.get('min')}-{x.get('max')}") for x in segments]
        for name, c in pairs:
            hit = _match(name, names)
            if hit is None:
                return f"No range '{name}'. Its ranges: {', '.join(names)}."
            segments[names.index(hit)]["color"] = hexes[c]
        if segments != vs.get(key):
            ops.append(op(vs, [key], segments))
            lines.append(("range colours", ", ".join(names), "recoloured"))
        return None

    return f"Colours cannot be set on a {display} chart."


def _shown(full: float, scale: float) -> float | int:
    """A full amount (500000) in the numbers a chart shows (5 when it shows lakhs)."""
    v = round(full * scale, 6)
    return int(v) if float(v).is_integer() else v


def _full(shown: Any, scale: float) -> str:
    """A goal as the full amount, for the preview ("500,000")."""
    try:
        v = float(shown) / scale
    except (TypeError, ValueError):
        return str(shown)
    return f"{v:,.0f}" if v.is_integer() or abs(v) >= 100 else f"{v:,.2f}"


def _table_columns(vs: JsonDict, cols: list[JsonDict]) -> list[JsonDict]:
    """The table's columns in order, each {name, enabled}: as saved, plus any column the save does not list."""
    saved = [dict(c) for c in vs.get("table.columns") or [] if isinstance(c, dict) and c.get("name")]
    known = {c["name"] for c in saved}
    return saved + [{"name": c["name"], "enabled": True} for c in cols if c["name"] not in known]


def propose_table_columns(
    ctx: Context, chart_id: Any = None, hide: list[Any] | None = None, show: list[Any] | None = None,
    rename: list[Any] | None = None, order: list[Any] | None = None,
) -> ToolResult:  # fmt: skip
    """Hide, show, rename or reorder the columns of a table chart."""
    card = _chart(ctx, chart_id)
    if isinstance(card, str):
        return {"error": card}
    if drawn(ctx, card).get("display") != "table":  # as the dashboard draws it
        return {
            "error": "Column settings are for table charts, and the dashboard draws this one as a "
            f"{drawn(ctx, card).get('display')}. To show it as a table first: propose_change display table."
        }
    vs: JsonDict = card.get(FIELD) or {}
    cols = _columns(card)

    def find(given: Any) -> JsonDict | str:
        col = _column(cols, given)
        return (
            col if col else f"This table has no column '{given}'. Its columns: {', '.join(c['label'] for c in cols)}."
        )

    table = _table_columns(vs, cols)
    before = [c["name"] for c in table if c.get("enabled", True)]
    ops: list[JsonDict] = []
    lines: list[tuple[str, str, str]] = []
    for names, enabled in ((hide or [], False), (show or [], True)):
        for given in names:
            col = find(given)
            if isinstance(col, str):
                return {"error": col}
            for c in table:
                if c["name"] == col["name"]:
                    c["enabled"] = enabled
    if order:
        picked = []
        for given in order:
            col = find(given)
            if isinstance(col, str):
                return {"error": col}
            picked.append(col["name"])
        table = [c for n in dict.fromkeys(picked) for c in table if c["name"] == n] + [
            c for c in table if c["name"] not in picked
        ]
    after = [c["name"] for c in table if c.get("enabled", True)]
    if not after:
        return {"error": "A table needs at least one column shown."}
    label = {c["name"]: c["label"] for c in cols}
    if table != _table_columns(vs, cols):
        ops.append(op(vs, ["table.columns"], table))
        lines.append(("columns shown", ", ".join(label[n] for n in before), ", ".join(label[n] for n in after)))
    for r in rename or []:
        if not isinstance(r, dict) or not r.get("column") or not str(r.get("new_name") or "").strip():
            return {"error": 'Each rename must be like {"column": "sum", "new_name": "Revenue"}.'}
        col = find(r["column"])
        if isinstance(col, str):
            return {"error": col}
        path = ["column_settings", column_key(col["name"]), "column_title"]
        old_title = get_path(vs, path)
        new_title = str(r["new_name"]).strip()[:60]
        ops.append(op(vs, path, new_title))
        lines.append(
            (f"{col['label']} column title", old_title if isinstance(old_title, str) else col["label"], new_title)
        )
    if not lines:
        return {"error": "Nothing to change: say which columns to hide, show, rename or put in which order."}
    return _save(ctx, card, ops, lines)


def propose_highlight(
    ctx: Context, chart_id: Any = None, column: str | None = None, operator: str | None = None, value: Any = None,
    color: str | None = None, whole_row: Any = False, remove: Any = False,
) -> ToolResult:  # fmt: skip
    """Colour a table's cells (or whole rows) by a rule, e.g. red when below target; or remove a column's rules.
    On a number tile: the number's colour by its value."""
    card = _chart(ctx, chart_id)
    if isinstance(card, str):
        return {"error": card}
    if color is not None:
        unheard = _said_colours(ctx, [str(color)], ctx.dashboard_of(card["id"]))
        if unheard:
            return {"error": unheard}
    shown = drawn(ctx, card).get("display")  # as the dashboard draws it
    if shown in ("scalar", "smartscalar"):
        return _number_rule(ctx, card, operator, value, color, remove)
    if shown != "table":
        return {
            "error": "Colour rules work on tables and number tiles. Other charts: colour by series (propose_chart_format)."
        }
    vs: JsonDict = card.get(FIELD) or {}
    cols = _columns(card)
    col = _column(cols, column)
    if col is None:
        return {"error": f"Which column? This table's columns: {', '.join(c['label'] for c in cols)}."}
    rules = [dict(r) for r in vs.get("table.column_formatting") or [] if isinstance(r, dict)]
    mine = [r for r in rules if col["name"] in (r.get("columns") or [])]
    before, done = _same_turn(ctx, card, "table.column_formatting")
    if before is not None:  # a rule asked in the same message: this one goes with it, never instead of it (BUG-36)
        rules = [dict(r) for r in before]
    if str(remove).lower() in ("true", "1", "yes"):
        if not mine:
            return {"error": f"The {col['label']} column has no colour rules."}
        kept = [r for r in rules if r not in mine]
        return _save(ctx, card, [op(vs, ["table.column_formatting"], kept)],
                     [(f"{col['label']} colour rules", f"{len(mine)}", "none")])  # fmt: skip
    sign = OPERATORS.get(str(operator or "").strip().lower())
    if sign is None:
        return {
            "error": f"operator must be one of: {', '.join(sorted(set(OPERATORS.values())))} (or words like below)."
        }
    if value is None or str(value).strip() == "":
        return {"error": "The rule needs a value, e.g. 50000."}
    rule_value: Any = str(value).strip()
    if col["number"]:
        try:
            num = float(str(value).replace(",", ""))
        except ValueError:
            return {"error": f"{col['label']} holds numbers: give a number for the rule."}
        rule_value = int(num) if num.is_integer() else num
    elif sign not in ("=", "!="):
        return {"error": f"{col['label']} holds text: use = or != for it."}
    if color is None:
        return {"error": "Which colour? Ask the user."}
    hex_color = _color(color, RULE_COLORS) or _color(color, COLORS)  # Metabase's rule shades, else any colour
    if hex_color is None:
        return {"error": "Use a colour name or a #hex code for the colour the user asked for."}
    row = str(whole_row).lower() in ("true", "1", "yes")
    rule = {
        "id": max([int(r.get("id") or 0) for r in rules] + [-1]) + 1,
        "columns": [col["name"]], "type": "single", "operator": sign, "value": rule_value, "color": hex_color,
        "highlight_row": row,
    }  # fmt: skip
    if any({k: v for k, v in r.items() if k != "id"} == {k: v for k, v in rule.items() if k != "id"} for r in rules):
        return {"error": "That colour rule is already there."}
    name = next((n for n, h in RULE_COLORS.items() if h == hex_color), hex_color)
    what = done + [f"{'rows' if row else 'cells'} {name} when {col['label']} {sign} {rule_value}"]
    had = f"{len(mine)} rule{'' if len(mine) == 1 else 's'}" if mine else "none"
    out = _save(ctx, card, [op(vs, ["table.column_formatting"], rules + [rule])],
                [(f"{col['label']} colour rules", had, "; ".join(f"+ {w}" for w in what))])  # fmt: skip
    _rule_words(ctx, out, what)
    return out


def _number_rule(ctx: Context, card: JsonDict, operator: Any, value: Any, color: Any, remove: Any) -> ToolResult:
    """A number tile's colour by its value: Metabase's colour ranges (scalar.segments), one range per rule."""
    vs: JsonDict = card.get(FIELD) or {}
    segments = [dict(x) for x in vs.get("scalar.segments") or [] if isinstance(x, dict)]
    had = f"{len(segments)}" if segments else "none"
    before, done = _same_turn(ctx, card, "scalar.segments")
    if before is not None and str(remove).lower() not in ("true", "1", "yes"):  # BUG-36: red below AND green above
        segments = [dict(x) for x in before]
    if str(remove).lower() in ("true", "1", "yes"):
        if not segments:
            return {"error": "This number has no colour rules."}
        return _save(
            ctx, card, [op(vs, ["scalar.segments"], [])], [("number colour rules", str(len(segments)), "none")]
        )
    sign = OPERATORS.get(str(operator or "").strip().lower())
    if sign not in ("<", "<=", ">", ">="):
        return {"error": "A number tile's rule is below or above a value (<, <=, >, >=)."}
    try:
        num = float(str(value).replace(",", ""))
    except ValueError:
        return {"error": "The rule needs a number, e.g. 100000."}
    if color is None:
        return {"error": "Which colour? Ask the user."}
    hex_color = _color(color, RULE_COLORS) or _color(color, COLORS)  # Metabase's rule shades, else any colour
    if hex_color is None:
        return {"error": "Use a colour name or a #hex code for the colour the user asked for."}
    bound: float | int = int(num) if num.is_integer() else num
    below = sign in ("<", "<=")
    seg = {"min": None if below else bound, "max": bound if below else None, "color": hex_color,
           "label": f"{'below' if below else 'above'} {bound:,}"}  # fmt: skip
    if seg in segments:
        return {"error": "That colour rule is already there."}
    name = next((n for n, h in RULE_COLORS.items() if h == hex_color), hex_color)
    what = done + [f"{name} when {sign} {bound:,}"]
    out = _save(ctx, card, [op(vs, ["scalar.segments"], segments + [seg])],
                [("number colour rules", had, "; ".join(f"+ {w}" for w in what))])  # fmt: skip
    _rule_words(ctx, out, what)
    return out


def _same_turn(ctx: Context, card: JsonDict, key: str) -> tuple[list[Any] | None, list[str]]:
    """Rules this chart got earlier in the same message (each rule is its own call, and the later call used to
    replace the earlier: "red below 1.5 lakh and green above 2 lakh" kept only green): (the rules after them,
    their words). (None, []) when there are none."""
    for p in reversed(list(ctx.proposals.values())):
        if p.get("kind") == "format" and p.get("chart_id") == card["id"]:
            new = next((o["new"] for o in p.get("ops") or [] if o.get("path") == [key] and o.get("set")), None)
            if isinstance(new, list):
                return new, list(p.get("rule_words") or [])
    return None, []


def _rule_words(ctx: Context, out: ToolResult, words: list[str]) -> None:
    if out.get("proposal_id") in ctx.proposals:
        ctx.proposals[out["proposal_id"]]["rule_words"] = words


def look_words(card: JsonDict) -> str:
    """What is set on a chart's look, briefly (for Gemini's view of the dashboard). "" when nothing is."""
    vs: JsonDict = card.get(FIELD) or {}
    parts = []
    for key, fmt in (vs.get("column_settings") or {}).items():
        if isinstance(fmt, dict) and number_words(fmt) != "plain number":
            name = key.split('"')[-2] if key.count('"') >= 4 else key
            parts.append(f"{name}: {number_words(fmt)}")
    for what, colour in chart_colours(card):
        parts.append(f"{what} colour {_colour_word(colour)}")
    if vs.get("graph.show_values"):
        parts.append("values shown")
    for axis in ("x", "y"):
        if vs.get(f"graph.{axis}_axis.labels_enabled") is False:
            parts.append(f"{axis} axis title hidden")
        elif vs.get(f"graph.{axis}_axis.title_text"):
            parts.append(f'{axis} axis "{vs[f"graph.{axis}_axis.title_text"]}"')
    if vs.get("graph.show_goal"):
        parts.append(f"goal {vs.get('graph.goal_value')}")
    hidden = [c.get("name") for c in vs.get("table.columns") or [] if isinstance(c, dict) and c.get("enabled") is False]
    if hidden:
        parts.append("hidden columns: " + ", ".join(str(h) for h in hidden))
    if vs.get("table.column_formatting"):
        parts.append(f"{len(vs['table.column_formatting'])} colour rule(s)")
    return "; ".join(parts)[:200]


_CHART = {"type": "integer", "description": "The chart."}
DECLARATIONS = [
    {
        "name": "propose_chart_format",
        "description": "Propose how ONE chart looks: number format (currency, percent, decimals, lakhs/crores), "
        "colour, values shown on the chart, axis titles, goal line. Give only what the user asked for.",
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": _CHART,
                "column": {"type": "string", "description": "Column the number format or colour is for. Leave out "
                           "for the chart's measure."},  # fmt: skip
                "number_style": {"type": "string", "enum": list(NUMBER_STYLES)},
                "currency": {"type": "string", "description": "3-letter code; INR (₹) if left out."},
                "decimals": {"type": "integer"},
                "unit": {"type": "string", "enum": [*UNITS, "none"], "description": "lakhs: 12.5 L; crores: 3.2 Cr."},
                "color": {
                    "type": "string",
                    "description": "One colour for the whole chart (every series): any colour name (blue, white, "
                    'navy ...) or #hex. Only a colour the user said, as they said it. "default": back to Metabase\'s '
                    "own colour (when the user asks to undo, reset or remove a colour).",
                },
                "colors": {
                    "type": "array",
                    "description": "A colour per series (bar/line split by a column, or each measure), pie slice, "
                    "waterfall part (increase, decrease, total) or gauge range. Only colours the user said.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": 'The series or slice, e.g. "UPI".'},
                            "color": {"type": "string"},
                        },
                        "required": ["name", "color"],
                    },
                },
                "show_values": {"type": "boolean", "description": "Print each value on the bars or line."},
                "prefix": {
                    "type": "string",
                    "description": "Text before each number (any chart, number tiles "
                    'too), e.g. "₹" or "Total: ". Empty string removes it.',
                },
                "suffix": {
                    "type": "string",
                    "description": 'Text after each number, e.g. " orders". Never '
                    '"%" to make counts a share of the total: that needs a pie or a 100% stack.',
                },
                "pie_percent": {
                    "type": "string",
                    "enum": ["legend", "inside", "both", "off"],
                    "description": "Pie: where the percentages show.",
                },
                "pie_total": {"type": "boolean", "description": "Pie: the total in the middle of the donut."},
                "stacked": {
                    "type": "string",
                    "enum": ["stacked", "100%", "none"],
                    "description": "Bars or areas of several series stacked on each other (100% = each bar "
                    "fills to 100%), or none = side by side.",
                },
                "x_axis_title": {"type": "string", "description": 'The new title the user gave. "" hides it.'},
                "y_axis_title": {"type": "string", "description": 'The new title the user gave. "" hides it.'},
                "x_axis_case": {
                    "type": "string",
                    "enum": list(CASES),
                    "description": "Upper / lower / title case of the x axis title the chart shows now (its own or "
                    "Metabase's default): worked out here, so leave x_axis_title out.",
                },
                "y_axis_case": {
                    "type": "string",
                    "enum": list(CASES),
                    "description": "As x_axis_case, for the y axis.",
                },
                "goal_value": {"type": "number", "description": "A full number (500000, not 5 L)."},
                "goal_label": {"type": "string"},
                "remove_goal": {"type": "boolean"},
            },
            "required": ["chart_id"],
        },
    },
    {
        "name": "propose_table_columns",
        "description": "Propose a TABLE chart's columns: hide, show, rename, or put them in an order.",
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": _CHART,
                "hide": {"type": "array", "items": {"type": "string"}},
                "show": {"type": "array", "items": {"type": "string"}},
                "rename": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"column": {"type": "string"}, "new_name": {"type": "string"}},
                        "required": ["column", "new_name"],
                    },
                },
                "order": {"type": "array", "items": {"type": "string"}, "description": "Columns in the new order."},
            },
            "required": ["chart_id"],
        },
    },
    {
        "name": "propose_highlight",
        "description": "Propose a colour rule: on a TABLE, colour a column's cells (or whole rows) when its value "
        "matches (red when revenue < 50000); on a NUMBER tile, the number's colour below or above a value. Only a "
        "colour the user said. remove=true takes the rules off.",
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": _CHART,
                "column": {"type": "string"},
                "operator": {"type": "string", "enum": ["<", ">", "<=", ">=", "=", "!="]},
                "value": {"type": "string", "description": "A number for number columns."},
                "color": {"type": "string", "description": "Any colour name or #hex code (the user's colour)."},
                "whole_row": {"type": "boolean"},
                "remove": {"type": "boolean"},
            },
            "required": ["chart_id"],
        },
    },
]
