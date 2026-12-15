"""Gemini tools for how a chart looks: number format (currency, percent, decimals, lakhs/crores), colour, values on
bars, axis titles, goal line; and a table's columns (hide, show, rename, order) and colour rules.
Each saves a proposal of kind "format" (app/changes/format.py): a list of exact settings, so Undo puts back only
those. The key names were taken from a chart formatted in Metabase 0.65's own editor."""

import uuid
from typing import Any

from app.ai.tools.context import Context
from app.changes.format import FIELD, changes_anything, column_key, get_path, op
from app.core.types import JsonDict, ToolResult
from app.integrations import metabase as m

COLORS = {  # names people say -> Metabase's own palette
    "blue": "#509EE3", "green": "#88BF4D", "red": "#EF8C8C", "orange": "#F9D45C", "yellow": "#F2D45C",
    "purple": "#A989C5", "teal": "#4CC5C0", "pink": "#F297C8", "grey": "#B8BBC3", "gray": "#B8BBC3",
    "dark blue": "#2D6BB3", "dark green": "#5A8F2E", "dark red": "#C24B4B", "black": "#4C5773", "brown": "#A7854B",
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


def _save(
    ctx: Context,
    card: JsonDict,
    ops: list[JsonDict],
    lines: list[tuple[str, str, str]],
    warnings: list[str] | None = None,
) -> ToolResult:
    if not changes_anything(ops):
        return {"error": "The chart already looks like that: " + "; ".join(f"{w}: {b}" for w, b, _ in lines) + "."}
    pid = uuid.uuid4().hex[:8]
    old = "; ".join(f"{what}: {before}" for what, before, _ in lines)
    new = "; ".join(f"{what}: {after}" for what, _, after in lines)
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "format",
        "chart_id": card["id"],
        "field": FIELD,
        "dashboard_id": ctx.dashboard_of(card["id"]),
        "chart_name": card.get("name"),
        "ops": ops,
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


def _color(given: Any, palette: dict[str, str]) -> str | None:
    key = str(given or "").strip().lower()
    if key.startswith("#") and len(key) in (4, 7) and all(ch in "0123456789abcdef" for ch in key[1:]):
        return key.upper()
    return palette.get(key)


# ---------------------------------------------------------------- the tools
def propose_chart_format(
    ctx: Context, chart_id: Any = None, column: str | None = None, number_style: str | None = None,
    currency: str | None = None, decimals: Any = None, unit: str | None = None, color: str | None = None,
    show_values: Any = None, x_axis_title: str | None = None, y_axis_title: str | None = None,
    goal_value: Any = None, goal_label: str | None = None, remove_goal: Any = None,
) -> ToolResult:  # fmt: skip
    """Number format, colour, values on the chart, axis titles and goal line of ONE chart."""
    card = _chart(ctx, chart_id)
    if isinstance(card, str):
        return {"error": card}
    display = card.get("display")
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

    if color is not None:
        asked = True
        if display == "pie":
            return {"error": "Slice colours of a pie chart cannot be changed here yet. Say so to the user."}
        if display not in GRAPHS:
            return {"error": f"Colours can be set on bar, line, area, row and combo charts, not on a {display}."}
        hex_color = _color(color, COLORS)
        if hex_color is None:
            return {"error": f"Use a colour name ({', '.join(c for c in COLORS if c != 'gray')}) or a #hex code."}
        which = _which(card, cols, column, measures, "a colour")
        if isinstance(which, str):
            return {"error": which}
        if len(which) > 1:
            return {"error": f"This chart has several lines or bar series ({', '.join(which)}): which one?"}
        path = ["series_settings", which[0], "color"]
        before = get_path(vs, path)
        ops.append(op(vs, path, hex_color))
        name = next((n for n, h in COLORS.items() if h == hex_color), hex_color)
        old_name = next((n for n, h in COLORS.items() if h == before), before if isinstance(before, str) else "default")
        lines.append(("colour", str(old_name), name))

    if show_values is not None:
        asked = True
        if display not in VALUE_CHARTS:
            return {"error": f"Values can be shown on bar, line, area, combo and waterfall charts, not on a {display}."}
        on = str(show_values).lower() in ("true", "1", "yes")
        if bool(vs.get("graph.show_values")) != on:  # not saved means hidden
            ops.append(op(vs, ["graph.show_values"], on))
        lines.append(
            ("values on the chart", "shown" if vs.get("graph.show_values") else "hidden", "shown" if on else "hidden")
        )

    for axis, title in (("x", x_axis_title), ("y", y_axis_title)):
        if title is None:
            continue
        asked = True
        if display not in GRAPHS:
            return {"error": f"A {display} chart has no axes."}
        text = str(title).strip()[:80]
        before = vs.get(f"graph.{axis}_axis.title_text") or "default"
        if vs.get(f"graph.{axis}_axis.labels_enabled") is False:
            before = "hidden"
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
        return {"error": "Say what to change: number_style, decimals, unit, color, show_values, axis titles or a goal."}
    return _save(ctx, card, ops, lines, warnings)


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
    if card.get("display") != "table":
        return {
            "error": "Column settings are for table charts. To show it as a table first: propose_change display table."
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
    color: str | None = "red", whole_row: Any = False, remove: Any = False,
) -> ToolResult:  # fmt: skip
    """Colour a table's cells (or whole rows) by a rule, e.g. red when below target; or remove a column's rules."""
    card = _chart(ctx, chart_id)
    if isinstance(card, str):
        return {"error": card}
    if card.get("display") != "table":
        return {"error": "Colour rules work on table charts only. Say so; it can be shown as a table first."}
    vs: JsonDict = card.get(FIELD) or {}
    cols = _columns(card)
    col = _column(cols, column)
    if col is None:
        return {"error": f"Which column? This table's columns: {', '.join(c['label'] for c in cols)}."}
    rules = [dict(r) for r in vs.get("table.column_formatting") or [] if isinstance(r, dict)]
    mine = [r for r in rules if col["name"] in (r.get("columns") or [])]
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
    hex_color = _color(color or "red", RULE_COLORS)
    if hex_color is None:
        return {"error": f"Use one of: {', '.join(RULE_COLORS)} (or a #hex code)."}
    row = str(whole_row).lower() in ("true", "1", "yes")
    rule = {
        "id": max([int(r.get("id") or 0) for r in rules] + [-1]) + 1,
        "columns": [col["name"]], "type": "single", "operator": sign, "value": rule_value, "color": hex_color,
        "highlight_row": row,
    }  # fmt: skip
    if any({k: v for k, v in r.items() if k != "id"} == {k: v for k, v in rule.items() if k != "id"} for r in rules):
        return {"error": "That colour rule is already there."}
    name = next((n for n, h in RULE_COLORS.items() if h == hex_color), hex_color)
    what = f"{'rows' if row else 'cells'} {name} when {col['label']} {sign} {rule_value}"
    had = f"{len(mine)} rule{'' if len(mine) == 1 else 's'}" if mine else "none"
    return _save(ctx, card, [op(vs, ["table.column_formatting"], rules + [rule])],
                 [(f"{col['label']} colour rules", had, f"+ {what}")])  # fmt: skip


def look_words(card: JsonDict) -> str:
    """What is set on a chart's look, briefly (for Gemini's view of the dashboard). "" when nothing is."""
    vs: JsonDict = card.get(FIELD) or {}
    parts = []
    for key, fmt in (vs.get("column_settings") or {}).items():
        if isinstance(fmt, dict) and number_words(fmt) != "plain number":
            name = key.split('"')[-2] if key.count('"') >= 4 else key
            parts.append(f"{name}: {number_words(fmt)}")
    for name, series in (vs.get("series_settings") or {}).items():
        if isinstance(series, dict) and series.get("color"):
            parts.append(
                f"{name} colour {next((n for n, h in COLORS.items() if h == series['color']), series['color'])}"
            )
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
                "color": {"type": "string", "description": "A colour name (blue, green, red ...) or #hex."},
                "show_values": {"type": "boolean", "description": "Print each value on the bars or line."},
                "x_axis_title": {"type": "string", "description": '"" hides it.'},
                "y_axis_title": {"type": "string", "description": '"" hides it.'},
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
        "description": "Propose a colour rule on a TABLE chart: colour a column's cells (or whole rows) when its "
        "value matches, e.g. red when revenue < 50000. remove=true takes the column's rules off.",
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": _CHART,
                "column": {"type": "string"},
                "operator": {"type": "string", "enum": ["<", ">", "<=", ">=", "=", "!="]},
                "value": {"type": "string", "description": "A number for number columns."},
                "color": {"type": "string", "enum": list(RULE_COLORS)},
                "whole_row": {"type": "boolean"},
                "remove": {"type": "boolean"},
            },
            "required": ["chart_id", "column"],
        },
    },
]
