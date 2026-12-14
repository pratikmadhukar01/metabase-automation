"""Per-request state for the tools: who the user is and which dashboards and charts they own."""

import re
from collections.abc import Iterable
from typing import Any

from app.core.types import JsonDict, Proposal
from app.integrations import metabase as m


class Context:
    """Per-request state: who the user is, which dashboards they own, proposals made so far."""

    def __init__(self, user_id: int, dashboard_ids: Iterable[int]) -> None:
        self.user_id = user_id
        self.dashboard_ids = set(dashboard_ids)
        self.proposals: dict[str, Proposal] = {}
        self._charts: dict[int, dict[int, JsonDict]] = {}  # dashboard_id -> {chart_id: summary}, cached for the request
        self._dash: dict[int, JsonDict] = {}
        self.said = ""  # the user's message now ("" outside a chat: no guess checks then)
        self.earlier = ""  # the chat before it and recent changes: what "it" can point to
        self.last_turn = ""  # just the previous question and answer ("rename the tabs?" -> "which ones?")

    def dashboard(self, dashboard_id: int) -> JsonDict:
        if dashboard_id not in self._dash:
            self._dash[dashboard_id] = m.get_dashboard(dashboard_id)
        return self._dash[dashboard_id]

    def charts_on(self, dashboard_id: int) -> dict[int, JsonDict]:
        if dashboard_id not in self._charts:
            dash = self.dashboard(dashboard_id)
            found = {}
            for dc in dash.get("dashcards", []):
                card = dc.get("card") or {}
                if card.get("id"):  # skip text/heading boxes
                    found[card["id"]] = summary(card)
            self._charts[dashboard_id] = found
        return self._charts[dashboard_id]

    def dashboard_of(self, chart_id: int) -> int | None:
        for d in sorted(self.dashboard_ids):
            if chart_id in self.charts_on(d):
                return d
        return None

    def owns_chart(self, chart_id: int) -> bool:
        return self.dashboard_of(chart_id) is not None


_WORD = re.compile(r"[a-z0-9]+")
_GENERIC = {"the", "and", "for", "by", "of", "filter", "chart", "total", "number", "count", "new", "per"}
# "it", "this one", "this chart": points at one chart. Not "this dashboard", "this tab", "all charts".
_POINTER = re.compile(r"\b(it|(this|that)(?!\s+(dashboard|tab|page|filter|heading|text|report)\b)|the chart)\b", re.I)
_EVERY = re.compile(r"\b(all|every|each|both)\b", re.I)


def words(text: Any) -> set[str]:
    return {w for w in _WORD.findall(str(text or "").lower().replace("_", " ")) if len(w) >= 3} - _GENERIC


def mentioned(name: Any, text: str) -> bool:
    """The text names this thing: its full name, or at least half of its meaningful words."""
    want, have = words(name), words(text)
    if not want:
        return False
    return str(name).lower() in text.lower() or len(want & have) * 2 >= len(want)


def unclear_chart(ctx: "Context", dashboard_id: int, chart_id: Any) -> str | None:
    """'make it a line chart' with no chart named now or before: Gemini must ask, not pick one."""
    charts = ctx.charts_on(dashboard_id) if ctx.said else {}
    if len(charts) < 2 or not _POINTER.search(ctx.said) or _EVERY.search(ctx.said):
        return None
    if any(mentioned(c["name"], ctx.said) or (c.get("display") and f"{c['display']} chart" in ctx.said.lower())
           for c in charts.values()):  # fmt: skip
        return None
    target = charts.get(int(chart_id)) if str(chart_id).isdigit() else None
    if target and mentioned(target["name"], ctx.earlier):
        return None
    names = ", ".join(f'"{c["name"]}"' for c in list(charts.values())[:8])
    return f"The user did not say which chart they mean. Do not guess: ask them which one ({names})."


_TAB_OR_FILTER = re.compile(r"\b(tabs?|filters?)\b", re.I)
_ABOUT_CHARTS = re.compile(r"\b(charts?|graphs?|titles?|visuals?)\b", re.I)


def wrong_kind(ctx: "Context", dashboard_id: int, args: JsonDict) -> str | None:
    """Renaming or removing a chart while the user talks about tabs or filters (and names no chart): the wrong thing."""
    removing = args.get("action") == "remove"
    if not ctx.said or not (args.get("field") == "name" or removing):
        return None
    about = _TAB_OR_FILTER.search(ctx.said) or _TAB_OR_FILTER.search(ctx.last_turn)
    chart = ctx.charts_on(dashboard_id).get(int(args["chart_id"])) if str(args.get("chart_id")).isdigit() else None
    if not about or _ABOUT_CHARTS.search(ctx.said) or (chart and mentioned(chart["name"], ctx.said)):
        return None
    if removing:
        return (
            f"The user is talking about {about.group(1).lower().rstrip('s')}s, not charts. Do not remove charts: "
            "use propose_remove_filter for filters (or say plainly what you cannot do)."
        )
    return (
        f"The user is talking about {about.group(1).lower().rstrip('s')}s, not chart titles. "
        "Use propose_rename for tabs or filters; do not rename a chart."
    )


_LAYOUT_WORD = (
    r"(sizes?|width|wide|height|tall|same|rows?|stack\w*|distribut\w*|arrang\w*|layout|align\w*|uniform|equal|grid)"
)
_WHOLE_LAYOUT = re.compile(
    rf"\b(all|every|each|both)\b.*\b{_LAYOUT_WORD}\b|\b{_LAYOUT_WORD}\b.*\b(all|every|each|both)\b"
    r"|\b(\w+)\s+(charts?|graphs?)\s+(per|in\s+(one|a|each|every|single))\s+(single\s+)?row\b|\bside\s+by\s+side\b",
    re.I,
)
_LAYOUT_FOLLOW_UP = re.compile(rf"\b{_LAYOUT_WORD}\b", re.I)


def whole_layout(ctx: "Context", dashboard_id: int, args: JsonDict) -> str | None:
    """A move or resize of ONE chart while the user asks to lay out every chart (same size, N per row, stacked):
    one chart at a time cannot do that (each step pushes the others around). Point Gemini to propose_arrange."""
    if not ctx.said or args.get("action") == "remove":
        return None
    asked = _WHOLE_LAYOUT.search(ctx.said) or (
        _LAYOUT_FOLLOW_UP.search(ctx.said) and _WHOLE_LAYOUT.search(ctx.last_turn)
    )  # "still not on one row" after "two charts in one row"
    chart = ctx.charts_on(dashboard_id).get(int(args["chart_id"])) if str(args.get("chart_id")).isdigit() else None
    if not asked or (chart and mentioned(chart["name"], ctx.said)):
        return None
    return (
        "The user wants every chart laid out together. Do not move or resize charts one by one: call propose_arrange "
        "ONCE (per_row: 1 full width, 2, 3 or 4 side by side; height in rows; tabs: leave out for every tab)."
    )


def summary(card: JsonDict) -> JsonDict:
    return {
        "id": card["id"],
        "name": card.get("name"),
        "display": card.get("display"),
        "description": card.get("description"),
    }
