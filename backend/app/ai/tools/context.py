"""Per-request state for the tools: who the user is and which dashboards and charts they own."""

import re
from collections.abc import Iterable
from typing import Any

from app.ai.intent import wants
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
        self.thread = ""  # the user's earlier messages of the request still being worked out (answers to questions)
        self.last_ask = ""  # the user's previous message ("rename the tabs" -> "the first two")
        self.last_reply = ""  # the assistant's previous message (what a "yes" agrees to)
        self.pending_new: list[str] = []  # titles of new charts waiting in an open preview (BUG-12)
        self.offered: list[JsonDict] = []  # charts checked with offer_charts this turn: the app lists them
        self.missing_values: set[str] = set()  # values the user asked for that are not in the data (BUG-110)
        self.hinted: set[str] = set()  # names a lookup found nothing for, already shown where the dashboard has them
        # a value the data has -> the user's own word for it ("Bengaluru": "Bangalore")
        self.renamed: dict[str, str] = {}
        self.judge: Any = None  # judge.make(...): short AI questions of meaning, set by the agent in a chat
        self.intent: Any = None  # the AI's reading of the message (app/ai/intent.py)
        self.reads_replies = False  # a real AI reads each reply before it is shown (app/ai/replies.py)
        self.reply_reads: list[Any] | None = None  # scripted readings (tests, eval replays)
        self.asked_count: int | None = None  # charts the user asked for, as the AI read it (0: no number)
        self.placed: dict[Any, Any] = {}  # where the AI read that the user puts a chart, per message and chart
        self.figures: set[str] = set()  # figures read from charts this turn: the only ones a reply may name
        self.sources: list[str] = []  # the charts (and filters) those figures came from, for the reply's source line
        self.source_figures: dict[str, set[str]] = {}  # each source's figures: only a source the reply uses is named
        self.refused_measure = ""  # a measure refused this turn ("revenue"): nothing else may stand in for it
        self.load_rules: Any = lambda dashboard_id: {}  # what the app remembers (set by the service: memory.rules)
        self._rules: dict[int | None, JsonDict] = {}

    def rules(self, dashboard_id: int | None) -> JsonDict:
        """The dashboard's rules and the user's habits in force there (app/services/memory.py), read once."""
        if dashboard_id not in self._rules:
            self._rules[dashboard_id] = self.load_rules(dashboard_id) or {}
        return self._rules[dashboard_id]

    def heard(self) -> str:
        """What the user asked for: now, earlier in the request, and what a "yes" agrees to (their message before).
        Live: "suggest charts about sales value (quantity times unit price)", then "yes, please": the formula was
        refused as not asked for."""
        return f"{self.said} {self.thread} {self.last_ask if agrees(self.said) else ''}".strip()  # '' outside a chat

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
                    found[card["id"]] = summary(card, dc)
            self._charts[dashboard_id] = found
        return self._charts[dashboard_id]

    def dashboard_of(self, chart_id: int) -> int | None:
        for d in sorted(self.dashboard_ids):
            if chart_id in self.charts_on(d):
                return d
        return None

    def owns_chart(self, chart_id: int) -> bool:
        return self.dashboard_of(chart_id) is not None


# a reply that agrees to what the assistant just offered: "yes", "ok add it", "sure, go ahead", "yes build it"
_AGREES = re.compile(
    r"^\s*(yes|yeah|yep|yup|ya|ok|okay|sure|go ahead|do it|please do|sounds good|perfect|great|correct|right|"
    r"add it|apply it|build it|make it so)\b",
    re.I,
)


def agrees(said: str) -> bool:
    return bool(_AGREES.search(said or ""))


def agrees_now(ctx: Any) -> bool:
    """The user's message only says yes to what the assistant last offered: the AI's reading (intent.py), else the
    older check."""
    return wants(ctx, "agrees", lambda: agrees(getattr(ctx, "said", "")))


# names put on the dashboard (tabs, filters) come from the user. These words leave the naming to the assistant ...
_LEAVES_NAMING = re.compile(
    r"\b(you (choose|pick|decide|name)|any names?|whatever( name)?|(name|call) (it|them) yourself|default names?|"
    r"your choice|up to you|suitable names?|good names?|some names?)\b",
    re.I,
)
# ... and these point back at names the assistant suggested earlier ("add the suggested names")
_EARLIER_NAMES = re.compile(
    r"\b(suggest\w*|recommend\w*|propos\w*|offered|mentioned|you (said|gave|wrote)|those|these|the same names?|"
    r"as (you said|above|before)|respectively)\b",
    re.I,
)


def _name_words(text: Any) -> set[str]:
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in _WORD.findall(str(text or "").lower())}


def named_by_user(ctx: "Context", name: Any) -> bool:
    """A name for the dashboard (a tab, a filter) must come from the user: said now or in their previous message,
    offered by the assistant and agreed to ("yes"), an earlier suggestion they point back at ("add the suggested
    names"), or left to the assistant in words ("you choose"). Outside a chat there is nothing to check."""
    if not ctx.said:
        return True
    asked = f"{ctx.said} {ctx.last_ask}"
    if _LEAVES_NAMING.search(asked):
        return True
    heard = asked + (f" {ctx.last_reply}" if agrees(ctx.said) else "")
    if _EARLIER_NAMES.search(ctx.said):
        heard += f" {ctx.earlier}"
    want = _name_words(name)
    return bool(want) and want <= _name_words(heard)


def ask_for_names(what: str, names: list[str]) -> str:
    return (
        f"The user did not give the name{'s' if len(names) > 1 else ''} {', '.join(repr(n) for n in names)} for "
        f"the {what}. Names come from the user: ask what to call {'them' if len(names) > 1 else 'it'} (you may "
        "suggest names and wait for a yes), and propose nothing for it until then."
    )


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


def _stem5(text: Any) -> set[str]:
    return {w[:5] for w in words(text)}


_TREND = re.compile(r"\b(trend|over time|timeline)\b", re.I)


def only_match(target: JsonDict, charts: Any, said: str) -> bool:
    """The chart the model picked is the only one the user's words point to: it shares a word with them ("signup"
    for "Customers by Signup Date") and no other chart does. BUG-06: a casual name was refused as unclear. "trend"
    counts for a line or area chart."""
    said_words = _stem5(said)

    def hits(c: JsonDict) -> int:
        trend = bool(_TREND.search(said)) and c.get("display") in ("line", "area")
        return len(_stem5(c.get("name")) & said_words) + trend

    best = hits(target)
    return best > 0 and all(hits(c) < best for c in charts if c is not target and c.get("id") != target.get("id"))


def unclear_chart(ctx: "Context", dashboard_id: int, chart_id: Any) -> str | None:
    """'make it a line chart' with no chart named now or before: Gemini must ask, not pick one."""
    charts = ctx.charts_on(dashboard_id) if ctx.said else {}
    if len(charts) < 2 or not wants(
        ctx, "unnamed_chart", lambda: bool(_POINTER.search(ctx.said)) and not _EVERY.search(ctx.said)
    ):
        return None
    if any(mentioned(c["name"], ctx.said) or (c.get("display") and f"{c['display']} chart" in ctx.said.lower())
           for c in charts.values()):  # fmt: skip
        return None
    target = charts.get(int(chart_id)) if str(chart_id).isdigit() else None
    if target and mentioned(target["name"], ctx.earlier):
        return None
    if target and only_match(target, charts.values(), ctx.said):  # "the signup trend chart": one chart says signup
        return None
    names = ", ".join(f'"{c["name"]}"' for c in list(charts.values())[:8])
    return f"The user did not say which chart they mean. Do not guess: ask them which one ({names})."


# "make the chart stacked", "those bars, I wanted them stacked": bars on top of each other (not "stack the charts")
_STACK_WORD = re.compile(r"\bstack(ed|ing)?\b|\bon top of (each|one) other\b", re.I)
_LAYOUT_THINGS = re.compile(r"\b(charts|tiles|cards|graphs|vertically|below|underneath|layout)\b", re.I)


def asks_bar_stack(text: str) -> bool:
    return bool(_STACK_WORD.search(text or "")) and not _LAYOUT_THINGS.search(text or "")


_TAB_OR_FILTER = re.compile(r"\b(tabs?|filters?)\b", re.I)
_ABOUT_CHARTS = re.compile(r"\b(charts?|graphs?|titles?|visuals?)\b", re.I)


_COLUMN = re.compile(r"\bcolumns?\b", re.I)
_CHART_WORD = re.compile(r"\b(charts?|graphs?)\b", re.I)
_TEXT_BOX = re.compile(r"\b(headings?|headers?|text\s*box(es)?|notes?|banners?|subtitles?)\b", re.I)


def wrong_kind(ctx: "Context", dashboard_id: int, args: JsonDict) -> str | None:
    """Renaming or removing a chart while the user talks about tabs, filters, headings or text boxes (and names no
    chart): the wrong thing."""
    removing = args.get("action") == "remove"
    if not ctx.said or not (args.get("field") == "name" or removing):
        return None
    chart = ctx.charts_on(dashboard_id).get(int(args["chart_id"])) if str(args.get("chart_id")).isdigit() else None
    if _COLUMN.search(ctx.said) and not _CHART_WORD.search(ctx.said):  # "rename the Sum column", "column title"
        return (
            "The user is talking about a table's columns, not the chart's title. Use propose_table_columns "
            "(rename, hide, show, order); do not rename or remove the chart."
        )
    if chart and mentioned(chart["name"], ctx.said):
        return None
    if _ABOUT_CHARTS.search(ctx.said):
        return None
    if _TEXT_BOX.search(ctx.said):
        return (
            "The user is talking about a heading or text box, not a chart. Use propose_edit_text (new words) or "
            "propose_remove_text (take it off), with its id from TEXT BOXES."
        )
    about = _TAB_OR_FILTER.search(ctx.said) or _TAB_OR_FILTER.search(ctx.last_ask)
    if not about:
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


_COUNT = r"([1-4]|one|two|three|four)"
_SIZE_ASKED = re.compile(  # a count only counts next to "per row", "in a row", "across", "columns" ("Tab 2" is no size)
    rf"\b{_COUNT}\s+((charts?|graphs?)\s+)?(per|in\s+(a|one|each)|on\s+(a|one|each))\s+(single\s+)?row\b"
    rf"|\b{_COUNT}\s+(across|columns?|wide)\b"
    r"|\b(half|full|wide|wider|widen|width|narrow\w*|tall\w*|height|short\w*|bigger|smaller|maxim\w*|minim\w*|"
    r"stack\w*)\b|\bper\s+row\b|\b(in|on)\s+(one|a|single)(\s+single)?\s+row\b|\bside\s+by\s+side\b",
    re.I,
)


def size_asked(text: str) -> bool:
    """The user gave a size or a number per row (not just "the same size as the others")."""
    return bool(_SIZE_ASKED.search(text or ""))


def kind_named(text: str, display: str) -> bool:
    """The message names charts of this type as a group: "the number tiles", "all bar charts", "the KPIs"."""
    from app.ai.tools.charts import TYPE_WORDS

    words = TYPE_WORDS.get(display)
    if not words or not text:
        return False
    group = rf"\b({words})\s+(charts?|graphs?|tiles?|cards?|boxes|visuals?)\b"
    if display == "scalar":
        group += r"|\bkpis?\b|\b(number|metric|stat)s\b"
    return bool(re.search(group, text, re.I))


def whole_layout(ctx: "Context", dashboard_id: int, args: JsonDict) -> str | None:
    """A move or resize of ONE chart while the user asks to lay out every chart (same size, N per row, stacked):
    one chart at a time cannot do that (each step pushes the others around). Point Gemini to propose_arrange."""
    if not ctx.said or args.get("action") in ("remove", "close_gap"):  # closing up one row is not every chart
        return None
    asked = _WHOLE_LAYOUT.search(ctx.said) or (
        _LAYOUT_FOLLOW_UP.search(ctx.said) and _WHOLE_LAYOUT.search(ctx.last_ask)
    )  # "still not on one row" after "two charts in one row"
    chart = ctx.charts_on(dashboard_id).get(int(args["chart_id"])) if str(args.get("chart_id")).isdigit() else None
    if not asked or (chart and mentioned(chart["name"], ctx.said)):
        return None
    if chart and kind_named(ctx.said, str(chart.get("display") or "")):
        return None  # live: "put all the number tiles in one row at the top" is those tiles, not every chart
    return (
        "The user wants every chart laid out together. Do not move or resize charts one by one: call propose_arrange "
        "ONCE (per_row: 1 full width, 2, 3 or 4 side by side; height in rows; tabs: leave out for every tab)."
    )


_TAB_MOVE = re.compile(  # charts to or from a tab ("move it to the top of the tab" is a layout, not a tab change)
    r"\b(move|moving|put|shift|transfer|merge|combine)\b.*\b(to|onto|into|on|from)\s+(the\s+)?(\w+\s+)?tabs?\b"
    r"|\b(delete|remove|drop|empty)\b.*\btabs?\b",
    re.I,
)
_TITLE_WORDS = re.compile(r"\b(title|titles|rename|renaming|call(ed)?|name it|name them)\b", re.I)


def tab_rename(ctx: "Context", dashboard_id: int, new_title: str) -> str | None:
    """A chart title change that is really a (wrong) way to do a tab change: the user asks to move charts between
    tabs or remove a tab, or the new title is a tab's name, and the user did not ask for a title."""
    if not ctx.said or _TITLE_WORDS.search(ctx.said):  # outside a chat (approve, dev tools): no guess checks
        return None
    tabs = [str(t.get("name", "")) for t in ctx.dashboard(dashboard_id).get("tabs") or []]
    is_tab = new_title.strip().lower() in {t.strip().lower() for t in tabs}
    if not is_tab and not (ctx.said and _TAB_MOVE.search(ctx.said)):
        return None
    return (
        "Do not rename charts for this: the user wants a tab change. Move charts onto an existing tab with "
        "propose_move_to_tab; remove a tab with propose_remove_tab (its charts move to move_to)."
    )


def summary(card: JsonDict, dc: JsonDict | None = None) -> JsonDict:
    """id, title, chart type and description. The type is the one the dashboard draws: a tile set up in Metabase's
    visualizer has its own (a chart saved as a table can be drawn as bars)."""
    out = {
        "id": card["id"],
        "name": card.get("name"),
        "display": card.get("display"),
        "description": card.get("description"),
    }
    viz = ((dc or {}).get("visualization_settings") or {}).get("visualization")
    if isinstance(viz, dict) and viz.get("display") and viz["display"] != card.get("display"):
        out["display"], out["saved_as"] = viz["display"], card.get("display")
    return out
