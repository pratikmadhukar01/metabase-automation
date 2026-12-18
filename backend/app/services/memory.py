"""What the assistant remembers: a dashboard's rules (everyone on it) and a user's habits (every dashboard).

Which wins, top first:
    1. what the user asks right now
    2. the dashboard's rules (saved: said with "always" / "from now on", or seen in two approved changes)
    3. the dashboard's own pattern (how most of its charts look now; worked out each time, never saved)
    4. the user's habits (the same rules, learned from them on any dashboard)
    5. the app's default
Learned in code only (no AI call): on Approve from what the change did, removed again on Undo. Simple rules (charts
per row, chart size, a chart type's colour) are applied in code; anything else is a note the AI gets in one line.
"""

import re
from typing import Any

from app.core.types import JsonDict, Proposal

GRID = 24
MAX_PER_ROW = 4
COLOUR_CHARTS = ("bar", "line", "area", "row", "combo")  # one colour for the whole chart (single series)
_TYPES = {"bar": "bar", "bars": "bar", "column": "bar", "columns": "bar", "line": "line", "lines": "line",
          "area": "area", "row": "row", "pie": "pie", "pies": "pie", "donut": "pie", "combo": "combo"}  # fmt: skip

ALWAYS = re.compile(
    r"\b(always|from now on|from here on|every ?time|by default|going forward|in (the )?future|each time|"
    r"remember (that|this|to)|never)\b", re.I)  # fmt: skip
FOR_ME = re.compile(
    r"\b(for me|my habit|(on |in )?(all |every |any )(of )?(my )?dashboards?|everywhere|(on|in) my dashboards)\b",
    re.I)  # fmt: skip
_QUESTION = re.compile(r"\s*(why|what|how|when|where|which|who|is|are|was|were|does|did|has|have)\b", re.I)
_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "1": 1, "2": 2, "3": 3, "4": 4}
_PER_ROW = re.compile(r"\b(one|two|three|four|[1-4])\s+(charts?\s+|graphs?\s+|cards?\s+)?(per|in a|in each|a|each)\s+row\b",
                      re.I)  # fmt: skip
_WIDTH = re.compile(r"\b(full|half|third|quarter)[ -]width\b", re.I)
_WIDTHS = {"full": GRID, "half": GRID // 2, "third": GRID // 3, "quarter": GRID // 4}
_TYPE_WORD = re.compile(r"\b(" + "|".join(_TYPES) + r")\b(\s+(charts?|graphs?))?", re.I)


def _colour_of(text: str) -> str | None:
    from app.ai.tools.format import _COLOUR_SAID  # the same colour words a colour change understands

    hit = _COLOUR_SAID.search(text)
    return hit.group(0).lower() if hit else None


def hex_of(colour: Any) -> str | None:
    from app.ai.tools.format import COLORS, _color

    return _color(colour, COLORS)


# ---------------------------------------------------------------- rules said in chat
def rules_said(text: str) -> list[tuple[str, Any]]:
    """The rules in "from now on ..." words: (key, value). What code cannot apply is one note in the user's words."""
    said = re.sub(r"\s+", " ", str(text or "")).strip()
    if not ALWAYS.search(said) or _QUESTION.match(said):  # "why is this always zero?" is no rule
        return []
    out: list[tuple[str, Any]] = []
    per_row = _PER_ROW.search(said)
    if per_row:
        out.append(("per_row", _NUMBERS[per_row.group(1).lower()]))
    width = _WIDTH.search(said)
    if width and not per_row:
        out.append(("chart_width", _WIDTHS[width.group(1).lower()]))
    colour = _colour_of(said)
    kind = _TYPE_WORD.search(said)
    alternate = re.search(r"\b(alternate|alternating|every other|odd|even)\b", said, re.I)
    if colour and hex_of(colour) and not alternate and not re.search(r"\b(only|never|not)\b", said, re.I):
        chart = _TYPES[kind.group(1).lower()] if kind else "any"
        if chart in COLOUR_CHARTS or chart == "any":
            out.append((f"color.{chart}", colour))
    if not out:  # "only bar charts", "alternate rows red", "never use pie charts": the AI follows it
        words = re.sub(r"^(ok(ay)?|please|hey|so)\b[ ,]*", "", said, flags=re.I).rstrip(" .!?")[:160]
        out.append(("note." + "_".join(re.findall(r"[a-z0-9]+", words.lower()))[:60], words))
    return out


def scope_said(text: str, can_edit: bool) -> str:
    """A rule said "for me" / "on all my dashboards" is the user's habit; else it is the dashboard's, when they may
    change the dashboard (a viewer's rule stays their own)."""
    return "user" if FOR_ME.search(text or "") or not can_edit else "dashboard"


# ---------------------------------------------------------------- rules an approved change teaches
def taught(p: Proposal, dash: JsonDict | None) -> list[tuple[str, Any]]:
    """What an approved change shows about how the user wants charts: per row, size, a chart type's colour."""
    out: list[tuple[str, Any]] = []
    kind, action = p.get("kind"), p.get("layout_action")
    if kind == "layout" and action == "arrange":
        a = p.get("arrange") or {}
        if a.get("per_row"):
            out.append(("per_row", int(a["per_row"])))
        if a.get("height"):
            out.append(("chart_height", int(a["height"])))
    elif kind == "layout" and action == "set_size":
        size = (p.get("layout_args") or {}).get("size") or {}
        if size.get("size_x"):
            out.append(("chart_width", int(size["size_x"])))
        if size.get("size_y"):
            out.append(("chart_height", int(size["size_y"])))
    elif kind == "format":
        args = p.get("args") or {}
        display = _display_of(dash, p.get("chart_id"))
        if args.get("color") and not args.get("colors") and display in COLOUR_CHARTS and hex_of(args["color"]):
            out.append((f"color.{display}", str(args["color"]).lower()))
    elif kind == "bundle":
        for item in p.get("items") or []:
            out += taught(item, dash)
    return out


def _display_of(dash: JsonDict | None, chart_id: Any) -> str | None:
    for dc in (dash or {}).get("dashcards") or []:
        card = dc.get("card") or {}
        if card.get("id") == chart_id:
            return str(card.get("display") or "")
    return None


def learn(store: Any, user_id: int, p: Proposal, dash: JsonDict | None) -> list[JsonDict]:
    """On Approve. The dashboard learns it (the user could change it, so they may teach it), and so do the user's
    habits. Said with "always": a rule at once; else it becomes one when seen again."""
    asked = str(p.get("request_text") or "")
    said = bool(ALWAYS.search(asked))
    mine = bool(FOR_ME.search(asked))
    rows = []
    for key, value in taught(p, dash):
        if not mine:
            rows.append(
                store.remember(
                    "dashboard",
                    p["dashboard_id"],
                    p["dashboard_id"],
                    user_id,
                    key,
                    value,
                    "said" if said else "repeated",
                    f"said:{p['id']}" if said else p["id"],
                )
            )
        rows.append(store.remember("user", user_id, p["dashboard_id"], user_id, key, value,
                                   "said" if said and mine else "repeated",
                                   f"said:{p['id']}" if said and mine else p["id"]))  # fmt: skip
    return rows


def forget(store: Any, user_id: int, dashboard_id: int, proposal_id: str) -> int:
    """On Undo: what that change taught is taken back."""
    return int(store.forget_change(proposal_id, [("dashboard", dashboard_id), ("user", user_id)]))


def save_said(store: Any, user_id: int, dashboard_id: int, text: str, can_edit: bool) -> list[JsonDict]:
    """'From now on ...' in chat: saved at once, before anything is approved."""
    scope = scope_said(text, can_edit)
    target = dashboard_id if scope == "dashboard" else user_id
    return [store.remember(scope, target, dashboard_id, user_id, key, value, "said", "chat")
            for key, value in rules_said(text)]  # fmt: skip


# ---------------------------------------------------------------- what is in force
def in_force(r: JsonDict) -> bool:
    return r["source"] == "said" or int(r.get("seen") or 0) >= 2


def rules(store: Any, user_id: int, dashboard_id: int | None) -> dict[str, JsonDict]:
    """key -> {value, scope, ...}: the dashboard's rules, then the user's habits where the dashboard has none."""
    out: dict[str, JsonDict] = {}
    if dashboard_id is not None:
        for r in store.preferences("dashboard", dashboard_id):
            if in_force(r):
                out[r["key"]] = dict(r)
    for r in store.preferences("user", user_id):
        if in_force(r) and r["key"] not in out:
            out[r["key"]] = dict(r)
    return out


def describe(key: str, value: Any) -> str:
    if key == "per_row":
        return f"{value} chart{'' if value == 1 else 's'} per row"
    if key == "chart_width":
        names = {GRID: "full width", GRID // 2: "half width", GRID // 3: "a third wide", GRID // 4: "a quarter wide"}
        return f"charts {names.get(value, f'{value} of {GRID} columns wide')}"
    if key == "chart_height":
        return f"charts {value} rows tall"
    if key.startswith("color."):
        kind = key.split(".", 1)[1]
        return f"{'charts' if kind == 'any' else kind + ' charts'} in {value}"
    return str(value)


def ai_line(found: dict[str, JsonDict]) -> str:
    """One short line for the AI. Code already applies sizes and colours; the line lets it say so and follow the
    notes. The user's words now always win."""
    if not found:
        return ""
    board = [describe(k, r["value"]) for k, r in found.items() if r["scope"] == "dashboard"]
    mine = [describe(k, r["value"]) for k, r in found.items() if r["scope"] == "user"]
    parts = ([f"this dashboard: {'; '.join(board)}"] if board else []) + (
        [f"the user's habits: {'; '.join(mine)}"] if mine else [])  # fmt: skip
    return ("Remembered preferences (" + " | ".join(parts) + "). Follow them for new charts and changes unless the "
            "user now asks otherwise; sizes and colours are applied by the app.")  # fmt: skip


def new_dashboard_look(found: dict[str, JsonDict]) -> JsonDict:
    """A new dashboard has no rules or pattern of its own: only the user's habits apply (charts per row, height,
    a chart type's colour)."""
    habits = {k: r["value"] for k, r in found.items() if r["scope"] == "user"}
    look: JsonDict = {}
    if "per_row" in habits:
        look["per_row"] = max(1, min(MAX_PER_ROW, int(habits["per_row"])))
    elif "chart_width" in habits:
        look["per_row"] = max(1, min(MAX_PER_ROW, round(GRID / max(1, int(habits["chart_width"])))))
    if "chart_height" in habits:
        look["size_y"] = max(2, min(40, int(habits["chart_height"])))
    colours = {k.split(".", 1)[1]: hex_of(v) for k, v in habits.items() if k.startswith("color.") and hex_of(v)}
    if colours:
        look["colors"] = {
            t: colours.get(t) or colours.get("any") for t in COLOUR_CHARTS if colours.get(t) or colours.get("any")
        }
    return look


# ---------------------------------------------------------------- how a new chart should look
def _most(values: list[Any]) -> Any:
    return max(set(values), key=lambda v: (values.count(v), str(v))) if values else None


def _chart_colour(dc: JsonDict) -> str | None:
    """The one colour a single-series chart is drawn in, if it was set."""
    vs = dc.get("visualization_settings") or {}
    card_vs = (dc.get("card") or {}).get("visualization_settings") or {}
    series = {**(card_vs.get("series_settings") or {}), **(vs.get("series_settings") or {})}
    colours = {str(s.get("color")).upper() for s in series.values() if isinstance(s, dict) and s.get("color")}
    return next(iter(colours)) if len(colours) == 1 else None


def pattern(dash: JsonDict, tab_id: Any, display: str | None) -> JsonDict:
    """How the dashboard's own charts look now: the size most of them have on this tab, and the colour charts of
    this type share (when at least two have it and none differs)."""
    charts = [dc for dc in dash.get("dashcards") or [] if dc.get("card_id")
              and (tab_id is None or dc.get("dashboard_tab_id") == tab_id)]  # fmt: skip
    out: JsonDict = {}
    if charts:
        out["size_x"] = _most([dc["size_x"] for dc in charts])
        out["size_y"] = _most([dc["size_y"] for dc in charts])
    same = [dc for dc in charts if str((dc.get("card") or {}).get("display")) == display]
    colours = [_chart_colour(dc) for dc in same]
    if len(same) >= 2 and all(colours) and len(set(colours)) == 1:
        out["color"] = colours[0]
    return out


def new_chart_look(found: dict[str, JsonDict], dash: JsonDict, tab_id: Any, display: str) -> JsonDict:
    """Size and colour for a new chart: the dashboard's rule, else its own pattern, else the user's habit, else
    two per row. "why" says where each came from (shown with the preview)."""
    seen = pattern(dash, tab_id, display)
    look: JsonDict = {"size_x": GRID // 2, "size_y": 6, "why": []}

    def width(key: str, v: Any) -> int:
        return GRID // max(1, min(MAX_PER_ROW, int(v))) if key == "per_row" else int(v)

    def pick(keys: list[str], to_value: Any, from_pattern: Any, label: str) -> None:
        for scope in ("dashboard", "pattern", "user"):
            if scope == "pattern":
                if from_pattern is not None:
                    look[label] = from_pattern
                    return
                continue
            for key in keys:
                r = found.get(key)
                if r is not None and r["scope"] == scope:
                    look[label] = to_value(key, r["value"])
                    whose = "this dashboard's rule" if scope == "dashboard" else "your habit"
                    look["why"].append(f"{describe(key, r['value'])}: {whose}")
                    return

    pick(["per_row", "chart_width"], width, seen.get("size_x"), "size_x")
    pick(["chart_height"], lambda k, v: int(v), seen.get("size_y"), "size_y")
    if display in COLOUR_CHARTS:
        pick([f"color.{display}", "color.any"], lambda k, v: hex_of(v), seen.get("color"), "color")
    look["size_x"] = max(2, min(GRID, int(look["size_x"])))
    look["size_y"] = max(2, min(40, int(look["size_y"])))
    return look
