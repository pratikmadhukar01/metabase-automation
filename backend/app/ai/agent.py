"""The chat brain: the AI model decides which tool to use, our backend runs it.

Flow per user message:
  1. Build the context (contexts.py, versioned): rules, dashboard data, recent chat, the tool list.
  2. Ask Gemini. If it asks for tools, run them (read-only), send the results back, repeat.
  3. If it asks for propose_change, our service validates it, builds the Before/After draft and the loop ends.
  4. Otherwise Gemini's text (an answer or a clarifying question) goes to the user.

Gemini never writes to Metabase and can only reach the dashboard the user has open.
Which model (Gemini, Claude, OpenAI ...) is set in .env; talking to it is in llm.py (LiteLLM), so the loop knows
no provider and is tested with a fake model.
"""

import contextvars
import inspect
import logging
import re
import threading
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Callable, Protocol, cast

from app.ai import contexts, intent, judge, llm, numbers, plain, replies, tools
from app.ai.intent import wants
from app.ai.llm import LLMModel, ModelBusy, ModelQuota, ModelTimeout, ModelUnavailable, classify  # noqa: F401
from app.ai.plain import FOR_THE_MODEL
from app.ai.tools import data as data_tools
from app.ai.tools import tables
from app.ai.tools.context import agrees, agrees_now, asks_bar_stack, mentioned, words
from app.core import pricing, tracing
from app.core.types import JsonDict
from app.integrations import metabase as m
from app.services.service import ConfirmFirst, Service, ServiceError, public

log = logging.getLogger(__name__)

MAX_STEPS = 6  # most tool round-trips for one message


@dataclass
class Turn:
    text: str | None = None
    calls: list = field(default_factory=list)  # [{"name": ..., "args": {...}}]
    usage: dict = field(default_factory=dict)  # tokens this model call used: input, output, cached


class Session(Protocol):
    """One conversation with a model: the first answer, then answers to tool results."""

    def first(self) -> Turn: ...

    def send_results(self, results: list[JsonDict]) -> Turn: ...


class Model(Protocol):
    """Anything that can start a Session: llm.LLMModel in the app (any provider), FakeModel in the tests."""

    def start(self, system: str, history: list[tuple[str, str]], declarations: list[JsonDict]) -> Session: ...


# ---------------------------------------------------------------- output guardrail
_ID_IN_PARENS = re.compile(r"\s*\((chart\s+)?id[:\s#]*(\d+)\)", re.I)
_ID_REF = re.compile(r"\b(chart\s+)?id[:\s#]*(\d+)\b", re.I)


def scrub_reply(text: str | None, charts: list[JsonDict]) -> str:
    """Output guardrail: users never see internal ids. "(id 43)" is dropped; "chart id 43" becomes the chart's name."""
    names = {c["id"]: contexts.clean(c["name"]) for c in charts}
    text = _ID_IN_PARENS.sub(lambda mt: "" if mt.group(1) or int(mt.group(2)) in names else mt.group(0), text or "")
    # live: "revenue by product category (3743)": a bare chart id in brackets after its name
    text = re.sub(r"\s*[(\[](?:#\s*)?(\d{2,})[)\]]", lambda mt: "" if int(mt.group(1)) in names else mt.group(0), text)

    def ref(mt: re.Match[str]) -> str:
        n = int(mt.group(2))
        if n in names:
            return f'"{names[n]}"'
        # BUG-123: "Customer ID 1234 spent the most" is data, not a chart: only "chart id N" is hidden
        return "that chart" if mt.group(1) else mt.group(0)

    return _ID_REF.sub(ref, text)


# a reply that says a change is ready or done: only true when a proposal was made (our code writes that message)
_DONE = (
    r"(changed|updated|added|applied|set up|made|created|built|included|generated|designed|combined|swapped|"
    r"replaced|inserted|coloured|colored|moved|renamed|removed|deleted|resized|sorted|filtered|fixed|put|proposed|"
    r"drafted|put together|assembled|configured|arranged|laid out|organi[sz]ed|prepped)"
)
CHECK_DATA_NOTE = (
    "NOTE FROM THE APP (not the user): your answer says some data is not available. Check it first with check_data "
    "(the raw data needed, in plain words), then answer: build or offer the chart when it is there; when it is not, "
    "say so in business words and offer what the data can show."
)
REJECTED_NOTE = (
    "NOTE FROM THE APP (not the user): the user is asking for this NOW. A rejected preview only means: do not "
    "suggest it again on your own. When they ask for it, build it: call the propose tool now. Do not mention the "
    "earlier preview."
)
# BUG-91 (live): "Add a bar chart of orders by hour of the day" was refused: "this chart was also recently rejected"
_CITES_REJECTION = re.compile(r"\b(rejected|declined|turned down|said no to|did ?n[o']t (want|approve|keep))\b", re.I)
_ASKS_TO_BUILD = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|now|then|please|pls|hey|hi)[,!]?\s+)*(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"(add|create|build|make|put|show|draw|plot|include|bring back|re-?add|redo|try|give me|change|rename|move|"
    r"remove|delete|turn|set|switch|split|group|apply)\b",
    re.I,
)


def refuses_for_a_rejection(said: str, text: str, ctx: Any = None, read: replies.Read | None = None) -> bool:
    """The user asked for a change in so many words and the reply turns it down because an earlier preview of it
    was rejected (only suggesting it again unasked is wrong)."""
    read = read or replies.Read(None, said, text)
    if not read.says("cites_rejection", lambda: bool(_CITES_REJECTION.search(text or ""))):
        return False
    return wants(ctx, "change", lambda: bool(_ASKS_TO_BUILD.search(said or "")))


HISTORY_ECHO = re.compile(r"^\s*\[proposed:", re.I)
ECHO_NOTE = (
    'NOTE FROM THE APP (not the user): you answered with a "[proposed: ...]" line. Those lines in the chat history are '
    "the app's record of EARLIER previews; writing one makes nothing. Do what the user's latest message asks: call "
    "the propose tool for it now, or ask one short question if it is unclear."
)
_NOT_ASKING = "".join(
    rf"(?<!\b{w} )"
    for w in (
        "shall",
        "should",
        "can",
        "could",
        "may",
        "will",
        "would",
        "if",
        "when",
        "once",
        "do",
        "must",
        "might",
        "and",
        "or",
        "that",
    )
)
_CLAIMS_CHANGE = re.compile(
    r"(^\s*\[proposed:|\bI(?:'ve|’ve| have) prepared\b|\bprepared (a|an|the|your)\b|"
    r"\b(look at|check|see|review|open) the preview\b|"
    r"\bthe preview (is|shows|has)\b|preview (is )?ready|approve or reject|compare before and after|"
    # v3 live: "I've built the new dashboard ... I've included an order count instead" when nothing was prepared
    # not a question or an offer: "Shall I set up these tabs?" (live: answered "nothing was prepared")
    rf"{_NOT_ASKING}\bI(?:'ve|’ve| have)?(?: (?:just|now|already|also|gone ahead and))? {_DONE}\b|"
    rf"\b(has|have|is|are) (?:now )?been {_DONE}\b|\b(is|are) now (live|ready|on (the|your) dashboard)\b)",
    re.I,
)


def claims_change(text: str) -> bool:
    """The older check, used when the AI's reading of the reply is not there."""
    return bool(_CLAIMS_CHANGE.search(text or ""))


_SQL_WORDS = re.compile(
    r"\b(CASE\s+WHEN|SELECT\s+\S+.*?\bFROM|GROUP\s+BY|ORDER\s+BY|LEFT\s+JOIN|INNER\s+JOIN|DATEDIFF|DATE_PART|"
    r"COALESCE|EXTRACT\s*\(|INTERVAL\s+'|WHERE\s+\w+\s*[=<>])",
    re.S,
)
PLAIN_NOTE = (
    "NOTE FROM THE APP (not the user): your answer uses technical words (SQL, the query builder, joins, schemas, or "
    "table and column code names). The user is a business reader who knows none of that: answer again in plain "
    "business words. Never say how a chart is made: just say what it shows and offer it (or build it). Name data the "
    'way a person would ("order date", not order_purchase_timestamp).'
)
_TECH_WORDS = re.compile(
    r"\b(SQL|query[- ]builder|MBQL|native query|schema|joins?|joined|joining)\b|`[^`\n]+`"
    r"|\b[a-z][a-z0-9]*_[a-z0-9_]+\b",
    re.I,
)
_YES_FIRST = re.compile(r"^\s*(yes|yep|yeah|absolutely|sure|of course|definitely|certainly)\b[^.!?\n]*[.!?]\s*", re.I)
_CANNOT = re.compile(
    r"\b(cannot|can't|can not|can’t|not possible|isn't possible|is not possible|unable to|"
    r"not able to|no way to|doesn't support|does not support)\b",
    re.I,
)


def technical(said: str) -> bool:
    """The user talks in technical words themselves (SQL, the query builder, code names): they may get them back."""
    return bool(_SQL_WORDS.search(said or "") or _TECH_WORDS.search(said or ""))


def sql_jargon(reply: str, said: str, ctx: Any = None, read: replies.Read | None = None) -> bool:
    """The reply uses SQL or other technical words while the user did not (BUG-26: "CASE WHEN ..." to a director;
    "the query builder cannot ... shall I build a SQL chart?" to a business user)."""
    reply = re.sub(r'"[^"\n]{0,200}"', "", reply or "")  # a chart's own title, in quotes, is its name
    read = read or replies.Read(None, said, reply)
    return read.says("jargon", lambda: bool(_SQL_WORDS.search(reply) or _TECH_WORDS.search(reply))) and not wants(
        ctx, "technical", lambda: technical(said)
    )


def no_false_yes(text: str, read: replies.Read | None = None) -> str:
    """BUG-26: "Yes, I can!" and then why it cannot: the opening yes goes, the honest rest stays."""
    head = _YES_FIRST.match(text or "")

    def older() -> bool:
        return bool(head and _CANNOT.search(text[head.end() :]) and not _CANNOT.search(head.group(0)))

    if (read or replies.Read(None, "", text)).says("yes_then_no", older):
        head = head or re.match(r"[^.!?\n]*[.!?]\s*", text or "")  # its first sentence, whatever the "yes" is called
    else:
        head = None
    if head:
        rest = text[head.end() :].lstrip()
        return rest[:1].upper() + rest[1:] if rest else text
    return text


def without_claims(text: str) -> str:
    """The model's words without its own "I've prepared a preview ..." sentences: the app's opening already says it
    (BUG-08: shown twice). Its other sentences (a question about a part it could not do) stay."""
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return " ".join(x for x in parts if x and not _CLAIMS_CHANGE.search(x)).strip()


# "suggest more charts", "any ideas?", "what else could I add": the chat answers, and the chips above the message box
# hold more, ready to try (kept apart from the chat; the reply only points to them)
_ASKS_IDEAS = re.compile(
    r"\b(suggest\w*|(any|some|more|few|give( me)?|got|have|share|your)\s+(\w+\s+){0,2}ideas?|recommend\w*|"
    r"what (else|more|other)\b.{0,30}\b(add|show|build|chart)|"
    r"(which|what) (charts?|graphs?) (should|could|can|would))\b",
    re.I,
)
CHIPS_NOTE = "You can also try the suggestions just above the message box."
_APP_NOTES = re.compile(re.escape(CHIPS_NOTE) + r"|^Remembered (for this dashboard|as your habit)\b.*$", re.M)


def without_app_notes(reply: str) -> str:
    """The assistant's reply without the lines the app added to it: what a "yes" agrees to is the reply itself (live:
    the "also" in the suggestions note read as "keep the charts on both tabs")."""
    return _APP_NOTES.sub("", reply or "").strip()


_BUILD_TOO = re.compile(
    r"^\s*(please\s+|yes\W+|ok\W+)?(add|build|create|make|put|draw)\b|" r"\b(and|then)\s+(add|build|create|make)\b",
    re.I,
)


def only_suggestions(said: str) -> bool:
    """Asks for ideas and not for a change ("suggest 2 charts ..."; not "add the charts you suggest", "suggest and
    add two charts")."""
    return bool(_ASKS_IDEAS.search(said or "")) and not _BUILD_TOO.search(said or "")


OFFER_NOTE = (
    "NOTE FROM THE APP (not the user): you suggested charts in words. Give them to offer_charts (title, display, "
    "table, query, explain; sql instead of table and query for one the query builder cannot make) so each is checked "
    "against the tables; the app then lists the ones that can be built."
)


# BUG-90: the rules call the person "the analyst" / "the user", and replies said "The analyst recently rejected ...".
_THEM = re.compile(
    r"\b(?P<the>[Tt]he) (?:analyst|user)(?P<own>'s|’s)?(?! (?:id|ids|table|column|field|name|names|role|list|group)s?\b)"
    r"(?: (?P<verb>has|is|was|does|wants|needs|asks|prefers|likes)\b)?"
)
_YOU_VERB = {"has": "have", "is": "are", "was": "were", "does": "do", "wants": "want", "needs": "need", "asks": "ask",
             "prefers": "prefer", "likes": "like"}  # fmt: skip


def to_you(text: str) -> str:
    """The person reading the reply is "you", never "the analyst" or "the user"."""

    def you(mt: re.Match[str]) -> str:
        word = "your" if mt["own"] else "you"
        word = word.capitalize() if mt["the"] == "The" else word
        return word + (f" {_YOU_VERB[mt['verb']]}" if mt["verb"] else "")

    return _THEM.sub(you, text)


def unchecked_offer(text: str, steps: list[JsonDict], names: list[str] | None = None) -> bool:
    """A reply that lists NEW charts to add (two or more, ending with an offer to build) without offer_charts. A list
    of the dashboard's own charts (tabs or groups of them) is no such offer: live, "group these charts into 2 or 3
    tabs" was sent back as an unchecked offer, the AI made up new charts, and the tab plan was lost."""
    if PLAN_START in (text or ""):  # a plan for a new dashboard: its yes builds it (checked then)
        return False
    return len(offered_items(text or "", names)) >= 2 and not any(s.get("tool") == "offer_charts" for s in steps)


def last_reply_in_full(service: Any, user_id: int, dashboard_id: int) -> str:
    """The assistant's latest message on this dashboard, as saved (not shortened)."""
    try:
        rows = service.store.messages(user_id, dashboard_id, 4)
    except Exception:  # noqa: BLE001  (a fake store in a test, or the database busy: the history copy is used)
        return ""
    return next((str(r["content"]) for r in reversed(rows) if r.get("role") == "assistant"), "")


_SQL_OFFER = re.compile(r"[^.!?\n]*\bSQL\b[^.!?\n]*\?", re.I)
NO_SQL_HERE = (
    "This chart needs a calculation your data access does not allow here, so it cannot be built. Your "
    "admin can allow it."
)


def offers_sql(text: str) -> bool:
    """The reply asks whether to do it in SQL ("Would you like me to build this chart using a SQL query instead?")."""
    return bool(_SQL_OFFER.search(text or ""))


def can_make_sql(ctx: Any, dashboard_id: int) -> bool:
    from app.ai.tools.build import sql_home

    return sql_home(ctx, dashboard_id) is not None


def without_sql_offer(text: str) -> str:
    """The reply without its offer of a SQL chart the app cannot make here, and saying so instead."""
    rest = _SQL_OFFER.sub("", text or "").strip()
    return f"{rest} {NO_SQL_HERE}".strip()


def picked_specs(plan: list[str], specs: list[JsonDict]) -> list[JsonDict]:
    """The saved specs of the offered charts the user picked; [] unless every picked one has its spec."""
    found = [next((sp for sp in specs if str(sp.get("title", "")).lower() == t.lower()), None) for t in plan]
    return [f for f in found if f] if found and all(found) else []


def offer_reply(offered: list[JsonDict]) -> str:
    """The suggested charts that passed the check, as the numbered list a "yes" builds (plan_items reads it)."""
    n = len(offered)
    lines = [f"{i}. **{o['title']}**: {o['explain'].rstrip('.')} ({o['display']} chart)." if o["explain"]
             else f"{i}. **{o['title']}** ({o['display']} chart)." for i, o in enumerate(offered, 1)]  # fmt: skip
    head = "Here is a chart you could add:" if n == 1 else f"Here are {n} charts you could add:"
    ask = "Would you like me to add it?" if n == 1 else "Would you like me to add any of these?"
    return "\n".join([head, "", *lines, "", ask])


_OFFER_INTRO = re.compile(r"^[^\n]*\b(here (is|are)|i (can|could) (add|suggest))\b[^\n]*\bcharts?\b[^\n]*:?\s*$",
                          re.I | re.M)  # fmt: skip


_ASKS_ABOUT_CHARTS = re.compile(r"[^.!?\n]*\b(charts?|offer|add (it|them|these|this))\b[^.!?\n]*\?", re.I)


def with_offer(text: str, offered: list[JsonDict], steps: list[JsonDict], names: list[str] | None = None) -> str:
    """The app's list of the checked charts, after what else the reply says (an answer, a tab plan). The charts the
    model sent to offer_charts (built or not), its "here are ..." line and its offer question are left out: the
    app's list replaces them."""
    rest = text or ""
    sent = {str(c.get("title") or "").strip().lower() for s in steps if s.get("tool") == "offer_charts"
            for c in (s.get("args") or {}).get("charts") or [] if isinstance(c, dict)}  # fmt: skip
    sent |= {str(o["title"]).lower() for o in offered} | {t.lower() for t in offered_items(rest, names)}
    for block, title in zip(_item_blocks(rest), _list_titles(rest)):
        if title.lower() in sent:
            rest = rest.replace(block, "")
    rest = _ASKS_ABOUT_CHARTS.sub("", _OFFER_ASK.sub("", rest))
    rest = _OFFER_INTRO.sub("", rest)
    rest = re.sub(r"\n{3,}", "\n\n", rest).strip()
    listed = offer_reply(offered)
    return f"{rest}\n\n{listed}" if len(re.sub(r"\W", "", rest)) >= 30 else listed


_FROM_LINE = re.compile(r"^[ \t*_]*From:[^\n]*\n?", re.I | re.M)


def with_renamed(text: str, ctx: Any) -> str:
    """An answer for a value the data names differently from the user ("Bengaluru" for their "Bangalore") says both,
    so a wrong match is seen at once (BUG-127). Added by the app when the reply does not say the data's name."""
    missing = [f"{real} (you wrote {wrote})" for real, wrote in getattr(ctx, "renamed", {}).items()
               if real.lower() not in (text or "").lower()]  # fmt: skip
    if not missing or not text:
        return text
    return f"{text.rstrip()}\n\nIn the data: {', '.join(missing)}."


def with_source(text: str, ctx: Any) -> str:
    """ "From: Revenue per City (City = Pune)" under an answer that quotes figures read this turn: the app's line,
    naming only the sources whose figures the reply uses (live: a first look without the city filter was named
    too). The model's own "From:" lines go (live: it copied the format with its own wording, or with nothing read).
    A lookup the reply does not use is not offered as a chart."""
    text = with_renamed(text or "", ctx)
    used = [s for s in ctx.sources if numbers.quotes_any(text, ctx.source_figures.get(s, ctx.figures))]
    line = f"From: {'; '.join(used)}" if used else ""
    if line and line in text:
        return text  # already added (the reply is passed here twice)
    if any("figures" in o for o in ctx.offered):
        ctx.offered[:] = [o for o in ctx.offered if "figures" not in o or numbers.quotes_any(text, o["figures"])]
    if not _FROM_LINE.search(text) and not line:
        return text
    text = re.sub(r"\n{3,}", "\n\n", _FROM_LINE.sub("", text)).strip()
    return f"{text}\n\n{line}" if line else text


def with_chips_note(reply: str, said: str) -> str:
    if not _ASKS_IDEAS.search(said or "") or CHIPS_NOTE in reply:
        return reply
    return f"{reply.rstrip()}\n\n{CHIPS_NOTE}"


def honest_reply(
    text: str, steps: list[JsonDict], said: str = "", ctx: Any = None, read: replies.Read | None = None
) -> str:
    """Output guardrail: nothing was prepared this turn, so a reply saying a preview is ready (or a change is done)
    is not true. Say so instead, with the real reason when one is known, so the user is never left looking for a
    preview that does not exist. A QUESTION keeps its answer: only the untrue sentences go (BUG-92: "why didn't you
    add it?" got "nothing was prepared ... say once more what to change")."""
    read = read or replies.Read(None, said, text)

    def claims(x: str) -> bool:
        return read.is_one(x, "claims_change", lambda: bool(_CLAIMS_CHANGE.search(x) or _POINTS_TO_PREVIEW.search(x)))

    if read.lines("claims_change") is None:
        if not _CLAIMS_CHANGE.search(text or ""):
            return text
    elif not any(claims(x) for x in replies.sentences(text)):  # (what the app wrote itself is no claim)
        return text
    if not wants(ctx, "change", lambda: not is_question(said)):
        parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
        kept = " ".join(x for x in parts if x and not claims(x))
        if len(re.sub(r"\W", "", kept)) >= 30:
            return kept.strip()
    return stopped_reply(steps)


_POINTS_TO_PREVIEW = re.compile(r"\b(preview|approve|review it|above)\b", re.I)
_QUESTION = re.compile(
    r"^\s*(why|how come|what happened|what did you|what have you|did you|have you|was it|is it|where did)\b|\?\s*$",
    re.I,
)
_WHY = re.compile(  # about what the ASSISTANT did, not "why is the last chart smaller?" (a fix is wanted there)
    r"\b(why|how come) (did|didn'?t|have|haven'?t|has|would|were|are) you\b|\bwhat (happened|did you do|have you done)\b"
    r"|\bwhy (are|were|is|was) (my|the|all|these|those)\b.{0,50}\b(changed|moved|renamed|removed|deleted|gone|swapped)\b",
    re.I,
)
_WHY_NOT = re.compile(r"^\s*why (not|don'?t you|do ?n[o']t we|not just)\b", re.I)  # "why not add a city filter?"
_ALSO_ASKS = re.compile(
    r"\b(please|pls|fix (it|this|that)|undo|revert|put (it|them|.{0,20}) back|change it back|restore|"
    r"make (it|them)|can you|could you|would you|i want|i need)\b",
    re.I,
)


def is_question(said: str) -> bool:
    """The user asked something ("why ...?", "did you ...?"), not for a change."""
    return bool(_QUESTION.search(said or "")) and not _ALSO_ASKS.search(said or "")


def asks_why(said: str) -> bool:
    """ "Why did you change ...?": a question or complaint about what happened, with no new change asked for. It is
    answered (what happened, and Undo in History restores it), never with another change (live, dashboard 717)."""
    if not _WHY.search(said or "") or _ALSO_ASKS.search(said or "") or _WHY_NOT.search(said or ""):
        return False
    rest = re.split(r"(?<=[.!?])\s+|\s+and\s+", said)
    return not any(_ASKS_TO_BUILD.search(x) for x in rest)


BUILD_NOT_OFFER = ("The user asked for this chart directly: build it now with propose_new_chart (or "
                   "propose_new_sql_chart when the query builder cannot make it). Offer charts only when they ask for "
                   "ideas.")  # fmt: skip


_OFFERS_INSTEAD = re.compile(
    r"\bhere is my plan\b|\b(shall|should) i (build|add|create|make) (it|this|that|them|these)\b|\bwould you like me to "
    r"(build|add|create|make) (it|this|that|them|these|one|a)\b|\bwant me to (build|add|create|make)\b",
    re.I,
)


def offers_instead(text: str, read: replies.Read | None = None) -> bool:
    """A reply that asks to build what was asked for, rather than building it."""
    return (read or replies.Read(None, "", text)).says(
        "offers_instead", lambda: bool(_OFFERS_INSTEAD.search(text or ""))
    )


_DIRECT_ASK = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|now|then|please|pls|hey|hi|so|also)[,!]?\s+)*(?:(?:can|could|would|will)\s+(?:you|u)\s+)?"
    r"(?:please\s+|pls\s+)?(?:add|create|build|make|put|show|draw|plot|include|give me|get me)\b"
    r"|^\s*(?:can|could|may)\s+i\s+(?:see|get|have)\b|^\s*i\s+(?:need|want|would like)\s+(?:a|an|the|to see|some)\b",
    re.I,
)
_SEVERAL = re.compile(r"\b(dashboards?|charts|graphs|tabs?|few|several|some|multiple|\d+ (charts|graphs))\b", re.I)
_CHART_WORD = re.compile(r"\b(charts?|graphs?|bar|line|pie|plot|kpi|card|tile|visual)\b", re.I)


_ASKS_CHANGE = re.compile(
    r"\b(add|build|create|remove|delete|drop|change|move|put|rename|resize|replace|swap|sort|filter|hide|turn|switch|"
    r"convert|copy|duplicate|undo|revert|fix|update|set|plot|draw|make (?:a|an|it|them|this|that|these|the|me|new)\b|"
    r"show (?:it|them|this|that) as)",
    re.I,
)


def asks_data_only(said: str) -> bool:
    """A question about the data with no change asked for ("how much did Mumbai make last week?"): answered, never
    turned into a change (live: the last answer's "add it as a chart?" offer was built instead)."""
    said = said or ""
    return bool(_DATA_QUESTION.search(said)) and not _ASKS_CHANGE.search(said) and not asks_for_chart(said)


def data_only(ctx: Any, said: str) -> bool:
    """A question about the data with no change asked for: the AI's reading of the message (intent.py), else the
    older check."""
    got = ctx.intent.wants("data_question") if getattr(ctx, "intent", None) is not None else None
    if got is None:
        return asks_data_only(said)
    return got and not ctx.intent.wants("change") and not ctx.intent.wants("build")


def asks_for_chart(said: str) -> bool:
    """ "Show average freight value by category", "can u make a chart showing which ...", "can I see orders by
    weekday": one chart asked for, not ideas (BUG-93, BUG-102). Each part of the message counts."""
    if only_suggestions(said) or _ASKS_IDEAS.search(said or ""):
        return False
    for part in re.split(r"[,;.!?]+|\bbut(?: now)?\b|\band then\b", said or ""):
        if not _DIRECT_ASK.search(part) or _SEVERAL.search(part):
            continue  # a dashboard or several charts are planned first (BUG-102 re-test: "build me a new dashboard")
        # "can you show me how many orders arrive late?": a question about the data, unless a chart is named
        if _ASKS_NUMBERS.search(part) and not _CHART_WORD.search(part):
            continue
        return True
    return False


_ASKS_NUMBERS = re.compile(r"\b(how many|how much|what (is|are|was|were)|which|who|when)\b", re.I)


DATA_ONLY_NOTE = ("The user asked a question about the data, not for a change: change nothing. Answer THIS question "
                  "with get_chart_data (a chart that shows it) or ask_data (no chart shows it). A chart offered "
                  "earlier is built only when they say yes to it.")  # fmt: skip
WHY_NOTE = ("The user is asking WHY (a question or complaint about what happened), not for a change. Answer it: say "
            "plainly what the last change did and why, and that Undo in History puts everything back. Propose a "
            "change only after they ask for one.")  # fmt: skip


# the last thing that stopped the turn, for when the model gives no usable answer (BUG-07: never a bare "say it again")
_WHICH_CHART = re.compile(r"ask them which one \((.+?)\)\.?$")
_FOR_THE_MODEL = FOR_THE_MODEL  # one list of what marks a sentence written for the model (BUG-44)


_TECH_IN_ERROR = re.compile(
    r"\b(joins?|columns?|schemas?|tables?|fields?|query|queries|sql|mbql|metric|group_by|unknown|database|syntax|"
    r"null|type error|[a-z]+_[a-z_]+|[a-z]+\.[a-z_]+)\b",
    re.I,
)


DATA_TOOLS = ("get_chart_data", "ask_data")


def stopped_reason(steps: list[JsonDict]) -> str | None:
    """The last refusal of this turn, in words a user can read: the chart question, else its first sentence when that
    sentence is about the dashboard (not an instruction written for the model)."""
    read = [str(st["error"]) for st in steps if st.get("tool") in DATA_TOOLS and st.get("error")]
    plain = (data_tools.SLOW, data_tools.FAILED, data_tools.SLOW_QUESTION, data_tools.FAILED_QUESTION)
    if read and read[-1] in plain:  # written for the user: a chart (or a lookup) too slow to read
        return read[-1]
    errors = [
        str(st["error"]) for st in steps if st.get("error") and (st.get("tool") in PROPOSERS or st["tool"] == "preview")
    ]
    for err in reversed(errors):
        which = _WHICH_CHART.search(err)
        if which:
            names = which.group(1).split(", ")
            return (
                "Which chart do you mean: "
                + (", ".join(names[:-1]) + " or " + names[-1] if len(names) > 1 else names[0])
                + "?"
            )
    if not errors:
        return None
    first = re.sub(r'^"[^"]{1,80}":\s*', "", errors[-1]).split(". ")[0].strip().rstrip(".")
    if not first or len(first) > 220 or _FOR_THE_MODEL.search(first) or _TECH_IN_ERROR.search(first):
        return None  # BUG-103 (live): "Unknown column 'Customer ID' for the join with Customers" reached the user
    return first[0].upper() + first[1:] + "."


LOOKUP_FAILED = ("Sorry, I could not work that out from the data this time. Could you ask it a little more simply, for "
                 "example one city or one period at a time?")  # fmt: skip


def stopped_reply(steps: list[JsonDict], ran_out: bool = False) -> str:
    reason = stopped_reason(steps)
    if any(st.get("tool") in DATA_TOOLS for st in steps) and not any(st.get("tool") in PROPOSERS for st in steps):
        if reason in (data_tools.SLOW, data_tools.FAILED, data_tools.SLOW_QUESTION, data_tools.FAILED_QUESTION):
            return reason
        return LOOKUP_FAILED  # BUG-124: a question got "name the chart and the change you want"
    if reason and reason.startswith("Which chart"):
        return f"I need to know the chart first. {reason}"
    if reason in (data_tools.SLOW, data_tools.FAILED):  # a question, not a change: nothing to say about changes
        return reason
    if reason:
        return f"Sorry, I could not prepare that, so nothing was changed. {reason}"
    tried = any(st.get("tool") in PROPOSERS and st.get("error") for st in steps)
    new = any(st.get("tool") in NEW_CHART_TOOLS or (st.get("args") or {}).get("is_new_chart")
              for st in steps)  # fmt: skip
    if new:  # live (BUG-42 re-test): "which chart?" makes no sense for a chart that does not exist yet
        return (
            "Sorry, I could not build that chart, so nothing was changed. Could you ask for a simpler version first "
            "(for example one measure), and then add the rest?"
        )
    if ran_out and not tried:
        return (
            "Sorry, I could not finish working that out, so nothing was changed. Could you name the chart and the "
            "change you want?"
        )
    return (
        "Sorry, I could not prepare that change, so nothing was changed. Could you tell me which chart and what "
        "should change?"
        if tried
        else "Sorry, nothing was prepared yet, so there is nothing to approve. Could you say once more what to change?"
    )


# sent when nothing was prepared: the model answers the user once more, in words, with the real reason (BUG-07)
FINAL_NOTE = (
    "NOTE FROM THE APP (not the user): nothing was prepared for this message and no more tools will run. Answer the "
    "user now in plain words, 1 to 3 short sentences: what stopped you (the real reason, from the results above) and "
    "the one question or choice that would let you do it (for example which chart they mean). Do not say a preview "
    "is ready, and do not name tools, ids or error messages."
)


# the plan the user just said yes to: "Here is my plan:\n1. Customers by Segment: bar chart ..."
_PLAN_LINE = re.compile(r"^\s*\d+[.)]\s*(\S.*)$", re.M)
_CHART_N = re.compile(r"^(chart|graph|visual|tile)\s*#?\d+$", re.I)
_PLAN_SETTING = re.compile(r"^(filters?|tabs?|(dashboard\s+)?(name|title)|layout|headings?|text|position|order)$", re.I)
_PLAIN = {"count", "total", "number", "sum", "the", "of", "and", "a", "an", "chart", "filter", "tab", "new", "by"}


# a list of charts the assistant offered: "1. **Monthly New Customers**: a line chart ... Would you like me to add any
# of these?" (BUG-62: after "yes, please" one of them was swapped for another chart without a word)
_OFFER_ASK = re.compile(
    r"\b(would you like|shall i|should i|do you want|want me to|like me to|can i)\b[^?]*"
    r"\b(add|build|create|make|include|put|set up|draw)\b[^?]*\?",
    re.I,
)
_ORDINALS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "fifth": 5,
             "5th": 5, "sixth": 6, "6th": 6, "last": -1}  # fmt: skip
_PICKS = re.compile(r"\b(?:#|no\.?\s*|number\s+|option\s+|idea\s+)?(\d)\b|\b(" + "|".join(_ORDINALS) + r")\b", re.I)
_TAKES = re.compile(r"\b(add|build|make|create|do|go with|take|include|want|like|need)\b", re.I)
_ALL = re.compile(r"\b(all|every|each|both|everything|any of these|all of them)\b", re.I)


def picked(items: list[str], said: str) -> list[str]:
    """The offered items the user chose: "1 and 3", "the first two", "the payment one"; all when they name none."""
    if _ALL.search(said):
        return items
    first_n = re.search(r"\b(?:first|top)\s+(two|three|four|five|\d)\b", said, re.I)
    if first_n:
        n = {"two": 2, "three": 3, "four": 4, "five": 5}.get(first_n.group(1).lower()) or int(first_n.group(1))
        return items[:n]
    chosen: list[int] = []
    for digit, word in _PICKS.findall(said):
        n = int(digit) if digit else _ORDINALS[word.lower()]
        n = len(items) if n == -1 else n
        if 1 <= n <= len(items) and n - 1 not in chosen:
            chosen.append(n - 1)
    if not chosen:  # named by its words: "yes, the payment types one"
        named = _stems(said) - _GENERIC - _LOOKS
        chosen = [i for i, t in enumerate(items) if named and (_stems(t) - _GENERIC) & named]
    return [items[i] for i in sorted(chosen)] or items


_REGROUPS = re.compile(r"\b(tabs?|group(s|ed|ing)?|move|moving|organi[sz]e|rearrange|sections?|layout)\b", re.I)


def offered_items(last_reply: str, names: list[str] | None = None) -> list[str]:
    """The numbered charts a reply offered to build ([] when it did not end by offering them). A plan that puts the
    dashboard's own charts into tabs or groups is no offer of new charts (live: "Shall I create these 3 tabs and
    move the charts onto them?" was sent back to be checked as charts, and the plan was lost). With the dashboard's
    chart names, an item that lists them ("Customers: Count by City, ...") is a group of them, not a new chart (one
    named like an existing chart may still be a new one: a copy for a new tab)."""
    ask = _OFFER_ASK.search(last_reply or "")
    if not ask or _REGROUPS.search(ask.group(0)):
        return []
    titles = _list_titles(last_reply)
    if not names:
        return titles
    blocks = _item_blocks(last_reply)
    own = {_entry(n) for n in names if n}
    new = [t for t, block in zip(titles, blocks) if not own & _entries(block)]  # a group lists the charts it holds
    return new if len(blocks) == len(titles) else titles


def _entry(text: str) -> str:
    """A list entry as a bare name: no markdown, ids, notes in brackets or numbering."""
    text = re.sub(r"\*+|`|\([^)]*\)|^\s*(\d+[.)]|[-•])\s*", "", str(text))
    return " ".join(text.split()).strip(" .:").lower()


def _entries(block: str) -> set[str]:
    """The names a numbered item lists: after its colon, and its bullets ("Customers: Count by City, Customers by
    Segment" or "Customers" then "- Count by City" lines)."""
    head, _, body = block.partition("\n")
    body = (head.partition(":")[2] + "\n" + body) if ":" in head else body
    return {_entry(e) for e in re.split(r",|;|\n|\band\b", body) if _entry(e)}


def _item_blocks(text: str) -> list[str]:
    """Each numbered item with the lines under it (its bullets), up to the next numbered item or a blank line
    followed by text that is not part of the list."""
    starts = [mt.start() for mt in _PLAN_LINE.finditer(text)]
    blocks = []
    for i, at in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(text)
        block = text[at:end]
        tail = re.search(r"\n\s*\n(?!\s*[-*•]|\s{2,})", block)  # the closing question after the list
        blocks.append(block[: tail.start()] if tail else block)
    return blocks


def _list_titles(text: str) -> list[str]:
    out = []
    for line in _PLAN_LINE.findall(text):
        line = line.replace("**", "").strip()
        label, colon, rest = line.partition(":")
        if colon and _PLAN_SETTING.match(label.strip()):
            continue
        if not colon or _CHART_N.match(label.strip()):  # "Chart 1: Order status, pie" / "Review scores (...), bar"
            label = rest if colon else line
        label = re.split(r",|\s[-–—]\s|\(", label.strip(), maxsplit=1)[0].strip(" *.")
        if label:
            out.append(label)
    return out


def takes_offer(ctx: Any) -> bool:
    """The message takes up what the assistant offered or planned (a yes, or picks from it), as the AI reads it; "ok
    thanks" takes nothing. Asked only when there is an offer to take (the read is waited for then)."""
    return wants(ctx, "agrees", lambda: True) and (
        wants(ctx, "change", lambda: True) or wants(ctx, "build", lambda: True)
    )


def may_take_offer(ctx: Any) -> bool:
    """The message may take up offered charts ("yes", "the second and the last one"): then the AI is asked which."""
    return any(wants(ctx, k, lambda: False) for k in ("agrees", "change", "build"))


def picked_by_ai(ctx: Any, offered: list[str], said: str, names: list[str] | None = None) -> list[str] | None:
    """The offered charts the user takes ("yes, 1 and 3", "the payment one", "all but the last"), as the AI reads
    their words; None when there is no reading. Only numbers of the list are kept. `names`: the dashboard's own
    charts (live: "make Payment Modes Share a bar chart" after an offer built the offered "Payment Value by Type",
    as the question did not say that chart is already there)."""
    own = "; ".join(n for n in names or [] if n)
    there = f"Charts already on the dashboard (none of them is on the list above): {own}.\n" if own else ""
    listed = "\n".join(f"{i}. {t}" for i, t in enumerate(offered, 1))
    verdict = judge.ask(ctx, (
        f'The assistant offered these new charts:\n{listed}\n{there}The user now writes: "{said}". Which of the '
        "offered charts do they ask to add? A request about a chart already on the dashboard (its type, colour, place, "
        "name ...) or for something not on the list picks none. "
        'Answer {"picked": [<numbers from the list>]} (every number when they take them all without choosing; [] '
        "when they take none, e.g. a thank-you or another request)."
    ))  # fmt: skip
    got = (verdict or {}).get("picked")
    if not isinstance(got, list):
        return None
    numbers = [n for n in dict.fromkeys(got) if isinstance(n, int) and 1 <= n <= len(offered)]
    if got and not numbers:
        return None  # only numbers that are not on the list: no usable reading
    return [offered[n - 1] for n in sorted(numbers)]


def plan_items(last_reply: str, said: str, names: list[str] | None = None) -> list[str]:
    """Titles of the plan (or the offered charts) the user is agreeing to now; [] when they are not saying yes to
    one. Only the ones they picked, when they pick ("yes, 1 and 3"). A list of the dashboard's own charts (names)
    is no list of new charts to build."""
    last_reply = last_reply or ""
    if not last_reply.startswith(PLAN_START):
        offered = offered_items(last_reply, names)
        if not offered or not (agrees(said) or (_TAKES.search(said) and _PICKS.search(said))):
            return []
        return picked(offered, said)
    if not agrees(said):
        return []
    # the plan's lines about the dashboard itself ("Filter: Customer State", "Tabs: ...") are not charts (v3 live:
    # "Not in this preview from the plan: Filter" while the filter was in it)
    return _list_titles(last_reply)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _PLAIN}


def in_plan(title: str, plan: list[str], said: str) -> bool:
    """Is this the plan's item (same words, give or take "Count of", "Total")? Or did the user name it just now?"""
    mine = _words(title)
    if not mine:
        return True
    return any(
        mine <= _words(t) or _words(t) <= mine or _all_of(title, t) for t in plan if _words(t)
    ) or mine <= _words(
        said
    )  # "Payment Types Breakdown" is the offered "Top 5 Payment Types"


def _all_of(title: str, item: str) -> bool:
    """The title has every word of the item, numbers aside ("Payment Types Breakdown" for "Top 5 Payment Types",
    "New Customers by Month" for "Monthly New Customers"; not "Customers by State")."""
    want = {w for w in _stems(item) - _GENERIC if not w.isdigit()}
    return bool(want) and want <= _stems(title)


def off_plan(call: str, args: JsonDict, plan: list[str], said: str) -> str | None:
    """A new chart that is not in the plan the user said yes to: refused, so nothing is swapped in silently."""
    if not plan or call not in NEW_CHART_TOOLS:
        return None
    titles = [args.get("title")] if call != "propose_new_dashboard" else [
        c.get("title") for c in args.get("charts") or [] if isinstance(c, dict)
    ]  # fmt: skip
    extra = [str(t) for t in titles if t and not in_plan(str(t), plan, said)]
    if not extra:
        return None
    return (
        f"The user said yes to these charts: {'; '.join(plan)}. \"{extra[0]}\" is not one of them. Build exactly "
        "these. If one cannot be built as described (a column it needs is not in the data), do not swap in another "
        "chart: build the others and tell the user which one is missing and why, and offer something close."
    )


# ---------------------------------------------------------------- the charts a request lists (BUG-18)
_GENERIC = {"order", "count", "numbe", "total", "avera", "sum", "chart", "value", "amoun", "graph", "breakdown"}
_LOOKS = {
    "stack",
    "bars",
    "bar",
    "pie",
    "donut",
    "line",
    "lines",
    "area",
    "table",
    "colou",
    "color",
    "side",
    "top",
    "full",
    "width",
    "wide",
    "small",
    "big",
    "large",
    "green",
    "red",
    "blue",
    "orang",
    "purpl",
    "yello",
    "label",
    "legen",
    "perce",
    "shown",
    "show",
    "displ",
    "style",
    "chart",
    "graph",
    "visua",
    "each",
    "a",
    "as",
    "in",
    "with",
    # "together in one chart", "combined", "both in the same chart": how to draw it, not another chart (v3 live)
    "toget",
    "one",
    "singl",
    "same",
    "combi",
    "both",
    "merge",
    "overl",
}


def _stems(text: str) -> set[str]:
    """Word stems ("deliveries", "delivered", "delivery" -> "deliv"), without filler words."""
    words = [re.sub(r"ies$", "y", w) for w in re.findall(r"[a-z0-9]+", text.lower())]  # "cities" is "city"
    return {w[:5] if len(w) > 5 else w.rstrip("s") for w in words
            if w not in _PLAIN and w not in {"vs", "per", "on", "in", "for", "with", "show", "showing", "chart", "top",
                                             "each", "over"}}  # fmt: skip


_UNDO_PART = re.compile(
    r"\b(undo|revert|reverse|roll ?back|put (the )?(old|previous|original) \w+ back|put back|change (it )?back|restore|"
    r"go back to (the )?(old|previous|original))\b",
    re.I,
)


def approved_parts(recent: str) -> list[str]:
    """The parts of the changes listed as approved and live ("Chart: what old -> new")."""
    parts, inside = [], False
    for line in recent.splitlines():
        if line.startswith("- "):
            inside = "APPROVED and live" in line
            if inside and not line.rstrip().endswith(":"):
                parts.append(line[2:].rsplit(" -> APPROVED", 1)[0])
        elif inside and line.strip().startswith("- "):
            parts.append(line.strip()[2:])
    return parts


_PART_KINDS = [
    (re.compile(r"\bcolou?rs?\b", re.I), "colour"),
    (re.compile(r"\b(rename|renamed|title|name)\b", re.I), "title "),
    (re.compile(r"\b(type|bar|line|pie|area|table)\b", re.I), "chart type"),
]


def undo_target(call: str, args: JsonDict, said: str, recent: str, charts: list[JsonDict]) -> str | None:
    """An undo of a part goes to a chart that part changed (BUG-48 live: "undo just the colour change" reset the
    colour of another chart), unless the user named the chart."""
    if call not in PROPOSERS or "chart_id" not in args or not _UNDO_PART.search(said):
        return None
    parts = approved_parts(recent)
    for asked, mark in _PART_KINDS:  # "undo just the colour change": only the colour parts
        if asked.search(_KEEP.split(said)[0]) and (kind := [p for p in parts if mark in p.lower()]):
            parts = kind
            break
    names = {c.get("id"): str(c.get("name") or "") for c in charts}
    name = names.get(args["chart_id"]) or names.get(_int(args["chart_id"]))
    touched = {p.split(":", 1)[0].strip().lower() for p in parts} | {  # a renamed chart goes by its new title now
        t.lower() for p in parts for t in re.findall(r'title "[^"]*" -> "([^"]*)"', p)
    }
    olds = [t for p in approved_parts(recent) for t in re.findall(r'title "([^"]*)" -> "', p)]
    new = str(args.get("new_value") or "")
    if (
        call == "propose_change"
        and args.get("field") == "name"
        and olds
        and new not in olds
        and new.lower() not in said.lower()
    ):  # "put the old title back" -> an invented "Monthly Orders"
        return (
            f'"{new}" is not the old title. The approved renames, old title first: '
            + "; ".join(p for p in approved_parts(recent) if "title " in p)
            + ". Use the old title exactly."
        )
    if not parts or not name or name.lower() in touched or name.lower() in said.lower():
        return None
    return (
        f'"{name}" was not changed by the approved changes the user means. The parts that can be undone: '
        + "; ".join(parts[:10])
        + ". Propose the reverse of the part they named, on that chart."
    )


def _int(x: Any) -> Any:
    try:
        return int(x)
    except (TypeError, ValueError):
        return x


_KEEP = re.compile(r"\b(?:but\s+)?(?:keep|keeping|leave|leaving|not|except|without)\b", re.I)
_TITLE_PART = re.compile(r'^(?P<chart>.+?): title "(?P<old>[^"]*)" -> "(?P<new>[^"]*)"$')
_COLOUR_PART = re.compile(r'^(?P<chart>.+?): "colour: (?P<old>[^"]*)" -> "colour: (?P<new>[^"]*)"$')


def undo_reverse(said: str, recent: str, charts: list[JsonDict]) -> JsonDict | None:
    """The reverse of the one approved part the user named ("undo only the rename"), as a tool call; None when it
    is not exactly one part, or not a title or a colour."""
    if not _UNDO_PART.search(said):
        return None
    parts = approved_parts(recent)
    said = _KEEP.split(said)[0]  # "undo only the rename, keep the colour": the colour stays
    kinds = [
        kind for words, mark in _PART_KINDS if words.search(said) and (kind := [p for p in parts if mark in p.lower()])
    ]
    if len(kinds) != 1 or len(kinds[0]) != 1:
        return None
    part = kinds[0][0]
    ids = {str(c.get("name") or "").lower(): c.get("id") for c in charts}
    if m := _TITLE_PART.match(part):
        cid = ids.get(m["new"].lower())
        return (
            {"name": "propose_change", "args": {"chart_id": cid, "field": "name", "new_value": m["old"]}}
            if cid
            else None
        )
    if m := _COLOUR_PART.match(part):
        renamed = {t["old"].lower(): t["new"].lower() for p in parts if (t := _TITLE_PART.match(p))}
        cid = ids.get(m["chart"].lower()) or ids.get(renamed.get(m["chart"].lower(), ""))  # renamed in the same change
        return {"name": "propose_chart_format", "args": {"chart_id": cid, "color": m["old"]}} if cid else None
    return None


def undo_part_note(said: str, recent: str) -> str | None:
    """When the user asks to undo part of a change and approved changes are listed, the note that sends the model
    back to propose the reverse of that part, with each part's exact old value (BUG-48)."""
    if not _UNDO_PART.search(said):
        return None
    parts = approved_parts(recent)
    if not parts:
        return None
    return (
        "NOTE FROM THE APP (not the user): the user asks to undo part of a change they approved. Those changes are "
        "live now, so the chart shows the NEW value; undoing a part means proposing the reverse: set that part back "
        "to its OLD value (the left side), exactly as written, and leave the other parts as they are. Approved parts:\n"
        + "\n".join(f"- {x}" for x in parts[:10])
        + "\nPropose the reverse of the part the user named now; if it is unclear which part, ask."
    )


def request_thread(history: list[tuple[str, str]]) -> str:
    """The user's earlier messages of the request still being worked out: going back while the assistant answered
    with a question ("What should the tab be called?"). An earlier request that got a preview, or an answer, is done:
    its words ("a city filter") must not count as asked for again."""
    out: list[str] = []
    asked = False
    for role, text in reversed(history):
        if role == "model":
            asked = text.rstrip().rstrip("*_ )").endswith("?")
            if not asked:
                break
        elif asked:
            out.append(text)
    return " ".join(reversed(out))


_PLACED = re.compile(
    r"\s+(?:on|in|under|to)\s+(?:the\s+)?(?:(?:[A-Z][\w&-]*\s*)+(?:tab)?|[\w&-]+(?:\s+[\w&-]+)?\s+tab)$"
)
_NOT_A_CHART = re.compile(
    r"\b(filters?|tabs?|heading|title)\b\s*$|^\s*(a|an|one|two|three|\d+)?\s*\w*\s*filters?\b", re.I
)


def listed_items(said: str) -> list[str]:
    """What a request lists after a colon ("a dashboard about delivery: late vs on time, average delivery days per
    state, and review score vs late delivery"), or as lines. [] when it lists fewer than two things."""
    lines = [ln.strip(" -*•\t") for ln in said.splitlines() if re.match(r"\s*([-*•]|\d+[.)])\s+\S", ln)]
    if len(lines) >= 2:
        return lines
    inside = re.findall(r"\(([^()]*,[^()]*)\)", said)  # "... (late vs on time, delivery days per state, ...)"
    if ":" not in said and not inside:
        return []
    tail = said.split(":", 1)[1] if ":" in said else inside[-1]
    items = [re.sub(r"^\s*(and|&|plus|also)\s+", "", x).strip(" .") for x in re.split(r"[,;]", tail)]
    # where a chart goes is not part of it ("orders over time on Trends", "... in the Sales tab"), and a filter,
    # tab or heading in the list is not a chart
    items = [y for y in (_PLACED.sub("", x).strip() for x in items) if not _NOT_A_CHART.search(y)]
    items = [x for x in items if len(_stems(x)) >= 2 and _stems(x) - _LOOKS - _GENERIC]  # "as stacked bars" is how
    return items if len(items) >= 2 else []  # to draw one, not another chart


_VERSUS = re.compile(r"\b(?:vs\.?|versus|against|compared (?:to|with))\b", re.I)


def _covers(title: str, item: str) -> bool:
    mine, want = _stems(title), _stems(item) - _GENERIC
    if not want:  # "orders", "count": the measure itself
        return bool(mine & _stems(item))
    return len(mine & want) * 2 >= len(want)


def matches_item(title: str, items: list[str]) -> bool:
    """A chart title is one of the listed items: it covers at least half of the item's own words (not "orders",
    "count"), and both sides of a comparison ("review score vs late delivery" is not "Review Scores")."""
    return any(
        _covers(title, i) and all(_covers(title, side) for side in _VERSUS.split(i) if _stems(side)) for i in items
    )


# words for the same thing in a request and in a chart's data ("revenue" is a sum of amount; "monthly" a date unit)
def _data_of(chart: JsonDict) -> str:
    """What a chart's data is, for the judge: its table and query (or SQL), as sent."""
    import json as _json

    return _json.dumps({k: chart.get(k) for k in ("table", "query", "sql") if chart.get(k)}, ensure_ascii=False)[:1500]


def off_list(call: str, args: JsonDict, items: list[str], ctx: Any = None) -> str | None:
    """New charts the request did not list are refused (QA T35: "late vs on time" became "Orders by Status"), and so
    is a listed title over other data (live re-test: "Orders delivered late vs on time" = a count by status)."""
    if not items or call not in NEW_CHART_TOOLS:
        return None
    charts = [args] if call != "propose_new_dashboard" else [c for c in args.get("charts") or [] if isinstance(c, dict)]
    for c in charts:
        title = str(c.get("title") or "")
        item = next((i for i in items if matches_item(title, [i])), None)
        if item is None:
            return (
                f"The user listed these charts: {'; '.join(items)}. \"{title}\" is none of them. Build only what "
                "was listed. If one cannot be built (for example it needs a calculation such as one date minus "
                "another), leave it out and say which one and why in your reply; never put a different chart in its "
                "place."
            )
        # does the data show what the item asks? judged by the AI from the real query, never by a synonym list
        verdict = judge.ask(ctx, (
            f'The user listed the chart "{item}". The chart made for it, titled "{title}", is this query: {_data_of(c)}. '
            "Does its data show what the listed chart asks, every part of it (a calculation such as days between two "
            "dates, or late = delivered after the estimated date, must be in the query)? Answer "
            '{"shows": true} or {"shows": false, "missing": "the part it lacks, in the user\'s words"}.'
        ))  # fmt: skip
        if verdict is not None and verdict.get("shows") is False:
            return (
                f'"{title}" does not show "{item}": its data has nothing for "{verdict.get("missing") or item}". A '
                "title must describe the data under it. Build what the item asks, or, if it needs a calculation this "
                "chart cannot make, leave that chart out and tell the user which and why."
            )
    return None


# ---------------------------------------------------------------- "that data does not exist" (BUG-19, BUG-76)
_HELD = r"\b(data|columns?|fields?|information|records?|stor(e|es|ed)|track(s|ed)?|record(s|ed)?)\b"
_NAMED = r"\b(data|columns?|fields?|information|records?|dates?|tables?)\b"
_SAYS_NO_DATA = re.compile(  # about the DATA, never what a chart can do ("the builder cannot compare two dates")
    r"\b(don'?t|do not|doesn'?t|does not|isn'?t|is not|aren'?t|are not|no|not|without|lacks?)\b[^.?!]{0,60}"
    + _HELD
    + r"|\b(don'?t|do not|doesn'?t|does not|has no|have no)\s+(have|contain|include|hold)?[^.?!]{0,60}"
    + _NAMED
    + r"|\b(can'?t|cannot|can not|unable to)\s+(see|find|access|locate)\b[^.?!]{0,60}"
    + _NAMED
    + r"|"
    + _NAMED
    + r"\s+(is|are)\s+(not|n't)\s+(available|there|stored|recorded|kept)\b",
    re.I,
)
_NOT_ABOUT_DATA = re.compile(  # access rights, and "I can't see the numbers themselves" (no live look-ups)
    r"\b(data\s+)?(access|permissions?|rights)\b|\bthe\s+(actual\s+|live\s+)?(data|numbers|results|figures)\s+"
    r"(itself|themselves|directly)\b",
    re.I,
)


# BUG-100 (live): "which city gives us the most money? just tell me" -> "São Paulo, by a significant margin", with no
# data read: the assistant sees the dashboard's design and the tables' columns, never the numbers
_DATA_QUESTION = re.compile(
    r"\b(which|what|whats|what's|who|how much|how many|tell me|show me|is it|are we|did we|do we)\b.{0,80}"
    r"\b(most|least|highest|lowest|top|"
    r"best|worst|biggest|smallest|more|less|total|average|number|count|growth|grew|trend|money|revenue|sales|orders?|"
    r"make|made|earn(?:ed|s)?|sell|sold|spen[dt]|customers?|amount|value|cancel(?:led|ed)?|refunds?|profit|margin)\b",
    re.I,
)
_NAMES_A_RESULT = re.compile(
    r"\b(the (most|highest|largest|biggest|lowest|least|best|worst|top)\b|tops\b|leads\b|by a (wide|significant|large|"
    r"clear|big) margin|ranks? (first|highest)|number one|came (first|top)|accounts? for \d|\d[\d,.]*\s*(%|percent|"
    r"orders|customers|sales)|(₹|R\$|\$|€|£|rs\.?)\s?\d)",
    re.I,
)
NUMBERS_NOTE = (
    "NOTE FROM THE APP (not the user): this is a question about the data, and you answered it without reading any. "
    "Read the chart that answers it with get_chart_data and answer with its figures exactly as written. If no chart "
    "on the dashboard answers it, look it up with ask_data. Never name a winner or a figure you did not read."
)
NO_NUMBERS_REPLY = ("I couldn't read that from the charts on this dashboard, so I won't guess a figure. Would you like "
                    "me to add a chart that shows it?")  # fmt: skip
_CANT_SEE = re.compile(
    r"\b(can(no|'|’)?t|cannot|unable to|not able to|don'?t have access to)\s+(directly\s+)?(see|look up|read|access|"
    r"view|check)\b[^.?!\n]{0,40}\b(numbers|data|figures|values|results|rows)\b",
    re.I,
)


def figures_note(bad: list[str], allowed: set[str]) -> str:
    """Sent back when a reply names figures that are not in the data read this turn."""
    some = ", ".join(sorted(a for a in allowed if re.search(r"\d", a))[:12])
    return (f"NOTE FROM THE APP (not the user): these figures in your reply are not in the data you read: "
            f"{', '.join(bad[:6])}. Use only figures exactly as get_chart_data wrote them (for example {some}); never "
            "add, round, convert or work out a number yourself.")  # fmt: skip


def unread_in_reply(said: str, text: str, ctx: Any, names: str = "") -> list[str]:
    """Figures in a reply about data the assistant read that are not in what it read."""
    return numbers.unread_figures(text, ctx.figures, said, names) if ctx.figures else []


def needs_data(said: str, text: str, ctx: Any, before: str = "", read: replies.Read | None = None) -> bool:
    """A data question answered without reading the data: a result named, an amount ("₹0", "32%") that is not in
    the conversation (live: "Mumbai made ₹0 last week" with nothing read), or "I can't see the numbers"."""
    if ctx.figures:
        return False
    if numbers.unread_amounts(text, said, before):  # live re-test: "whats revenue in bangalore" -> a made-up ₹85.6L
        return True  # an amount nothing read is never said, whatever the question's wording
    asked = wants(ctx, "data_question", lambda: bool(_DATA_QUESTION.search(said or "")))
    read = read or replies.Read(None, said, text)
    return asked and (
        read.has("names_result", lambda: bool(_NAMES_A_RESULT.search(text or "")))
        or read.has("cannot_look", lambda: bool(_CANT_SEE.search(text or "")))
    )


def names_a_result(said: str, text: str) -> bool:
    """A question about the data answered with a result the assistant cannot know."""
    return bool(_DATA_QUESTION.search(said or "")) and bool(_NAMES_A_RESULT.search(text or ""))


def without_results(text: str, bad: list[str] | None = None, read: replies.Read | None = None) -> str:
    """The reply without its sentences that name a result it did not read (or the given figures); the fixed reply
    when nothing is left."""
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())

    read = read or replies.Read(None, "", text)

    def wrong(x: str) -> bool:
        if bad:
            return any(b in x for b in bad)
        return read.is_one(x, "names_result", lambda: bool(_NAMES_A_RESULT.search(x))) or read.is_one(
            x, "cannot_look", lambda: bool(_CANT_SEE.search(x))
        )

    kept = " ".join(x for x in parts if x and not wrong(x)).strip()
    return kept if len(re.sub(r"\W", "", kept)) >= (10 if bad else 30) else NO_NUMBERS_REPLY


_UNDO = re.compile(
    r"^\s*(please\s+)?(undo|revert|reverse|roll ?back)\b|\b(undo|revert) (it|that|this|what|the last|my|everything|"
    r"all)\b|\bput (it|them|everything) back\b|\bchange it back\b",
    re.I,
)
_BARE_YES = re.compile(
    r"^\s*(yes|yep|yeah|yup|ok(ay)?|sure|go ahead|do it|please do|yes please|ok do it|fine)[\s.!]*$", re.I
)
_OTHER_ONE = re.compile(r"\b(the other one|not (that|this) one|a different one)\b", re.I)
_SAYS_WHAT = re.compile(r"\b(make|change|rename|move|add|remove|delete|put|show|colou?r|type|line|bar|pie|title|filter|"
                        r"tab|size|bigger|smaller|sort|top)\b", re.I)  # fmt: skip
_HAS_CHOICES = re.compile(r"(^\s*\d+[.)]\s|\bor\b[^.?!\n]*\?)", re.M | re.I)
_APP_PREVIEW = re.compile(r"^I've prepared a preview\b")


_ADD_IT = re.compile(
    r"^\s*(?:(?:yes|yeah|yep|ok(?:ay)?|sure)\b[\s,.!]*)?(?:please\s+)?(?:add|build|create|make|do)\s+"
    r"(?:it|that|this|them|those|these)(?:\s+(?:please|now|too))?[\s.!]*$",
    re.I,
)


def _names_one(said: str, charts: list[JsonDict]) -> bool:
    """The message names a chart of the dashboard: it says what it means."""
    return any(str(c.get("name", "")).lower() in (said or "").lower() for c in charts if c.get("name"))


def context_reply(said: str, last_reply: str, history: list[JsonDict], pending: list[JsonDict],
                  charts: list[JsonDict], ctx: Any = None) -> str | None:  # fmt: skip
    """Messages that only make sense against what happened, answered from it (no model call):
    - "undo what you just did" with nothing approved (BUG-109: pointed to Undo in History),
    - a bare "yes" when nothing waits for one (BUG-107: the rejected preview was proposed again),
    - "no not that one, the other one" with nothing to choose from (BUG-108: every chart was laid out again)."""
    approved = [p for p in history if p.get("status") == "applied"]
    newest = max(history, key=lambda p: p.get("created_at") or 0, default={})
    if (not pending and newest.get("status") != "applied" and wants(ctx, "undo", lambda: bool(_UNDO.search(said or "")))
            and not wants(ctx, "other_one", lambda: False)):  # fmt: skip
        if not approved:
            return ("Nothing has been approved yet, so there is nothing to undo: a preview you reject never changes "
                    "the dashboard. Tell me what you would like to change.")  # fmt: skip
        return ("Your last preview was not approved, so it never changed the dashboard and there is nothing to undo "
                "from it. To take back an earlier approved change, use Undo on it in History.")  # fmt: skip
    not_approved = newest.get("status") in ("rejected", "superseded", "expired", "stale")
    if not pending and not_approved and wants(ctx, "why", lambda: asks_why(said or "")):
        # BUG-130 (live, 523): "who told you to change my pie??" after rejected previews got "I mixed up which chart".
        # Said only from the record: with no preview on record the model answers (it may have been changed elsewhere)
        head = f"Your last preview ({public(newest)['summary'].rstrip('. ')}) was not approved, so it changed nothing."
        if not approved:
            return (f"{head} No change from this chat has been approved; History lists every approved change, with "
                    "Undo for each.")  # fmt: skip
        last = max(approved, key=lambda p: p.get("created_at") or 0)
        return (f"{head} The last change you approved was: {public(last)['summary'].rstrip('. ')}. To take it back, "
                "use Undo on it in History.")  # fmt: skip
    closed = newest.get("status") in ("rejected", "superseded", "expired", "stale")
    if (_APP_PREVIEW.match(last_reply or "") and not pending and closed
            and wants(ctx, "agrees", lambda: bool(_BARE_YES.match(said or ""))) and not _names_one(said, charts)):  # fmt: skip
        how = "was rejected" if newest.get("status") == "rejected" else "is no longer open"
        return (f"That preview {how}, so nothing is waiting for a yes. Tell me what you would like to change, or ask "
                "for it again.")  # fmt: skip

    def add_it() -> bool:
        return bool(_ADD_IT.match(said or ""))

    if ("?" not in (last_reply or "") and not pending and not _APP_PREVIEW.match(last_reply or "")
            and wants(ctx, "agrees", add_it) and wants(ctx, "change", add_it)  # "ok thanks" asks for nothing
            and not _names_one(said, charts)):  # fmt: skip
        # live: "yes add it" after an answer that offered nothing: older offers were looked up and built again
        return "Which chart would you like me to add? Tell me what it should show."

    def bare_other() -> bool:
        return (
            bool(_OTHER_ONE.search(said or "")) and not _SAYS_WHAT.search(said or "") and len((said or "").split()) <= 8
        )

    if not _HAS_CHOICES.search(last_reply or "") and wants(ctx, "other_one", bare_other):
        named = [c for c in charts if str(c.get("name", "")).lower() in (said or "").lower()]
        if not named:
            return "Which one do you mean? Tell me the chart (or tab, or filter) by its name, and what to change."
    return None


_TYPE_ASK = re.compile(
    r"\b(make|turn|change|switch|convert|show)\b[^.?!]{0,40}?\b(into |to |as )?(a |an )?(bar|line|pie|area|row|donut|"
    r"doughnut|scatter|funnel|combo|number|scalar|table)( chart| graph)?\b",
    re.I,
)
_MORE_THAN_TYPE = re.compile(
    r"\b(filter|only|sort|top|bottom|per|where|group|by|month|week|year|day|colou?r|title|rename|call it|size|bigger|"
    r"smaller|wider|move|tab|limit|exclude|include|between|sum|average|count|total|copy|duplicate|new|another|second|"
    r"add|create|build)\b",
    re.I,
)
OTHER_THAN_TYPE = ("propose_query", "propose_sql", "propose_layout", "propose_arrange", "propose_chart_format",
                   "propose_highlight", "propose_table_columns", "propose_new_chart", "propose_new_sql_chart",
                   "propose_duplicate_chart", "propose_new_dashboard")  # fmt: skip
TYPE_ONLY_NOTE = ("The user asked only for a chart type of a chart on the dashboard. Use propose_change with field "
                  "display. If the chart already has that type, tell them so in one sentence; never make a new chart "
                  "or change anything else instead.")  # fmt: skip


def asks_type_only(said: str) -> bool:
    """ "actually make it a bar chart again": the chart type and nothing else."""
    return bool(_TYPE_ASK.search(said or "")) and not _MORE_THAN_TYPE.search(said or "")


_REDO = re.compile(
    r"\b(same (thing|change|again|as (last time|before))|(like|as) (last time|before)|you did (last time|before)|"
    r"do (it|that) again|repeat (it|that|the last))\b",
    re.I,
)


def asks_redo(said: str) -> bool:
    """ "Do the same thing you did last time": the last change again, nothing new."""
    return bool(_REDO.search(said or ""))


def redo_mismatch(made: JsonDict, last: JsonDict | None) -> str | None:
    """An error when a "same as last time" change is not the last change (another kind or another dashboard edit)."""
    if not last:
        return ("There is no earlier change in this chat. Ask the user what they would like done; never guess a "
                "change.")  # fmt: skip
    said = public(last)["summary"].rstrip(". ")
    status = {"applied": "approved", "rejected": "rejected", "undone": "undone"}.get(str(last.get("status")), "")
    edit_type = lambda p: (p.get("edit") or {}).get("type")  # noqa: E731
    if (made.get("kind") or "chart") == (last.get("kind") or "chart") and edit_type(made) == edit_type(last):
        return None
    return (
        f'The user means the LAST change: "{said}"{" (" + status + ")" if status else ""}. Propose exactly that '
        "again, or ask which change they mean. Never make a different change."
    )


def says_no_data(text: str, read: replies.Read | None = None) -> bool:
    """The reply says some data is not there ("there is no cost column", "I can't see the delivery dates"): the app
    then has it checked against every table (check_data) before the user hears it. Not a refusal about access rights,
    nor "I can't see the numbers themselves"."""
    return (read or replies.Read(None, "", text)).says(
        "says_no_data", lambda: bool(_SAYS_NO_DATA.search(_NOT_ABOUT_DATA.sub("", text or "")))
    )


_NEW_DASHBOARD = re.compile(
    r"\b(new|another|separate|second)\s+dashboard\b|\b(create|make|build)\s+(me\s+)?a\s+dashboard\b", re.I
)
STACK_TOOLS = ("propose_chart_format", "propose_query", "propose_new_chart", "propose_new_dashboard")
_CORRECTION = re.compile(
    r"\b(it|its|those|these|them|they|that|this|the bars|the new (one|chart)|i wanted|i meant|instead|not what i)\b",
    re.I,
)


NEW_CHART_TOOLS = ("propose_new_chart", "propose_new_sql_chart", "propose_new_dashboard")
DATA_REWRITES = ("propose_sql", "propose_query")  # they replace what an existing chart shows
# a question or a request for a new chart: then a word of a chart's name does not point at that chart.
# Live: "How many orders were placed each month in 2017?" rewrote and renamed "Revenue by Month".
_ASKS_RENAME = re.compile(r"\b(re-?name|title|name|call(ed)?|label|heading)\b", re.I)
_ASKS_NEW = re.compile(r"\b(new|add|create|build|another|extra)\b", re.I)
_ASKS_INFO = re.compile(
    r"^\s*(how|what|which|who|when|where|why|is|are|do|does|did|can|could|tell|give|list|show me)\b|\?\s*$", re.I
)
_CHART_KIND_WORDS = {"bar": "bar", "line": "line", "area": "area", "pie": "pie", "scalar": "number", "table": "table",
                     "row": "bar", "combo": "combo", "funnel": "funnel", "progress": "progress", "gauge": "gauge"}  # fmt: skip


def unasked_chart(ctx: Any, target: Any, said: str, charts: list[JsonDict]) -> str | None:
    """What an existing chart shows is only rewritten when the user's words point to that chart: its name now or
    earlier in the chat, a word of its name, its kind ("the pie"), "all charts", or "it" after it was discussed.
    Live v3 test: asked "do we have delivery data? show average delivery days by state", the AI first failed to build
    the new chart, then replaced "Monthly orders and revenue" with SELECT 1 ("test")."""
    chart = next((c for c in charts if str(c.get("id")) == str(target)), None)
    if chart is None:
        return None
    name = str(chart.get("name") or "")
    kind = _CHART_KIND_WORDS.get(str(chart.get("display") or ""))
    said_l = said.lower()
    named = name.lower() in said_l or (bool(words(name)) and words(name) <= words(said))  # the whole name
    if (named or mentioned(name, ctx.thread or "")
            or (kind and re.search(rf"\b(the|that|this|those|these|my)\s+{kind}s?\b", said_l))
            or re.search(r"\b(all|every)\b.{0,20}\b(charts?|graphs?)\b", said_l)):  # fmt: skip
        return None
    if (mentioned(name, said) or _stems(name) & _stems(said)) and not (
        wants(ctx, "build", lambda: bool(_ASKS_NEW.search(said) or _ASKS_INFO.search(said)))
        or wants(ctx, "data_question", lambda: False)
    ):
        return None  # a word of its name, not in a question or a request for a new chart ("revenue only for 2017")
    last_reply, last_ask = getattr(ctx, "last_reply", "") or "", getattr(ctx, "last_ask", "") or ""
    if (agrees_now(ctx) or "?" in last_reply) and (mentioned(name, last_reply) or mentioned(name, last_ask)):
        return None  # "yes" to an offer naming this chart, or the answer to a question about it
    if re.search(r"\b(it|its|this|that|those|these|the chart)\b", said_l) and (
            mentioned(name, last_reply) or mentioned(name, last_ask)):  # fmt: skip
        return None  # "make it ...": the chart of the last exchange (not any chart named somewhere before)
    return (
        f'The user did not ask to change "{name}": nothing in their message points to that chart (a shared word such '
        'as "month" is not enough; a question or a request for something new never changes an existing chart). '
        "Never rewrite or rename a chart they did not ask about, and never build something else in place of what "
        "they asked. Answer with a NEW chart: propose_new_chart, or propose_new_sql_chart when the query builder "
        "cannot do it. If it cannot be built at all, say so plainly and ask."
    )


def off_intent(ctx: Any, call: str, args: JsonDict, said: str, charts: list[JsonDict]) -> str | None:
    """A change of another kind than the one asked for is refused, so nothing is offered in its place.
    BUG-14: "make the chart stacked" became "values on the chart: shown" (and a data rewrite).
    BUG-12: with a new chart waiting in the preview, "those bars ..., I wanted them stacked" changed an existing
    chart the user never named."""
    if call not in PROPOSERS:
        return None
    if wants(ctx, "stacked_bars", lambda: asks_bar_stack(said)) and (
        call not in STACK_TOOLS or (call == "propose_chart_format" and args.get("stacked") in (None, ""))
    ):
        return (
            "The user asked for stacked bars. Use propose_chart_format with stacked (or, when they named a split such "
            "as 'by segment', propose_query adding only that group_by). If it cannot be done, say why; do NOT offer "
            "a different change in its place."
        )
    if call not in ("propose_new_dashboard", "propose_duplicate_dashboard") and wants(
        ctx, "new_dashboard", lambda: bool(_NEW_DASHBOARD.search(said))
    ):
        return (  # live (BUG-18 re-test): a new SQL chart was put on the open dashboard instead
            "The user asked for a NEW dashboard; this changes the dashboard that is open. Build the new dashboard "
            "with propose_new_dashboard from the charts that can be built without SQL, and say in business words which "
            "asked-for charts could not be added to it (they can be added to the dashboard afterwards). If none can "
            "be built, say so and ask."
        )
    target = args.get("chart_id")
    renames = (
        call == "propose_change"
        and str(args.get("field") or "").lower() in ("name", "title")
        and not _ASKS_RENAME.search(said)
    )  # a title change nobody asked for (live: with an unasked rewrite)
    if (call in DATA_REWRITES or renames) and target is not None and ctx.said:
        refused = unasked_chart(ctx, target, said, charts)
        if refused:
            return refused
    if ctx.pending_new and target is not None and call not in NEW_CHART_TOOLS and _CORRECTION.search(said):
        named = [c["name"] for c in charts if mentioned(c["name"], said)]
        if not named:
            name = next((c["name"] for c in charts if c["id"] == target), "that chart")
            pending = "; ".join(f'"{t}"' for t in ctx.pending_new)
            return (
                f"The user is correcting the new chart in the open preview ({pending}), which is not on the dashboard "
                f'yet, not "{name}". Propose that new chart again with the correction (propose_new_chart, same title; '
                "stacked for stacked bars): it replaces the open preview. Never change an existing chart they did not "
                "name."
            )
    return None


def offered_names(last_reply: str, said: str, tabs: list[str]) -> dict[str, str]:
    """{tab: name} the assistant's last reply gave existing tabs ("Tab 1 (Customer Insights)"), when the user now
    says yes to it: a yes means those names too."""
    if not agrees(said):
        return {}
    out = {}
    for tab in tabs:
        found = re.search(rf"(?<!\w){re.escape(tab)}(?!\w)\**\s*\(\s*\**([^()\n]{{2,40}}?)\**\s*\)", last_reply, re.I)
        label = found.group(1).strip(" *\"'") if found else ""
        if label and label.lower() != tab.lower() and not re.search(r"\d|\b(charts?|empty|tab)\b", label, re.I):
            out[tab] = label
    return out


def names_left_out(offered: dict[str, str], prepared: list[JsonDict]) -> dict[str, str]:
    """The offered tab names nothing prepared puts on (a rename, or a new tab of that name)."""
    given = set()
    for p in prepared:
        for item in p.get("items") or [p]:
            edit = item.get("edit") or {}
            given |= {str(r.get("new")).lower() for r in edit.get("renames") or [] if r.get("what") == "tab"}
            if edit.get("type") == "add_tab":
                given.add(str(edit.get("name")).lower())
    return {tab: name for tab, name in offered.items() if name.lower() not in given}


_UNKNOWN_COLUMN = re.compile(r"Unknown column '([^']+)'")


def already_prepared(call: str, args: JsonDict, prepared: list[JsonDict]) -> bool:
    """The same tool with the same arguments is already in this preview (the explanation aside)."""

    def same(a: JsonDict) -> JsonDict:
        return {k: v for k, v in (a or {}).items() if k not in ("explain", "reason")}

    return any(p.get("tool") == call and same(p.get("args") or {}) == same(args) for p in prepared)


def why_not_built(item: str, steps: list[JsonDict], table_with: Any = None) -> str:
    """Why a chart the user said yes to is not in the preview, from the last failed try at it ("" when unknown).
    `table_with(column)` names another table that has the column: then the data has it, the chart needs that table
    too (live: "the data has no order status column" while orders has it)."""
    for s in reversed(steps):
        title = str((s.get("args") or {}).get("title") or "")
        if s.get("error") and title and in_plan(title, [item], ""):
            col = _UNKNOWN_COLUMN.search(str(s["error"]))
            if col:
                raw = re.split(r"→|\.", col.group(1))[-1].strip()  # "category_names → x" is x
                name = raw.replace("_", " ")
                other = table_with(raw) if table_with else None
                if other:
                    return f"{name} is in the {other} table; ask me to add it from there"
                return f"the data has no {name} column"
            return "it could not be built from this data"
    return ""


def table_with(ctx: Any, dashboard_id: int, column: str) -> str | None:
    """A table this dashboard can use that has the column (by its name, or its words: "order status")."""
    want = re.sub(r"[^a-z0-9]", "", column.lower())
    try:
        for db in tables.dashboard_databases(ctx, dashboard_id):
            for t in tables.tables_in(ctx, db):
                if any(re.sub(r"[^a-z0-9]", "", str(f.get("name", "")).lower()) == want for f in t.get("fields") or []):
                    return str(t.get("table") or t.get("name"))
    except (m.MetabaseError, KeyError, TypeError, AttributeError):
        return None
    return None


def missing_from_plan(plan: list[str], prepared: list[JsonDict]) -> list[str]:
    """Plan items that nothing in the preview matches (said in the reply, never left out silently)."""
    names = [
        str(x) for p in prepared for x in (p.get("new_title"), p.get("chart_name"), p.get("name"), p.get("label"),
                                           *((p.get("args") or {}).get(k) for k in ("title", "name", "label")))
        if x
    ]  # fmt: skip
    names += [str(c.get("title")) for p in prepared for c in (p.get("args") or {}).get("charts") or []
              if isinstance(c, dict) and c.get("title")]  # fmt: skip
    return [t for t in plan if not any(in_plan(n, [t], "") for n in names)]


# asks to delete or change the stored data itself: never possible here (the database login is read-only)
_DATA_CHANGE = re.compile(
    r"\b(delete|drop|truncate|wipe|erase|insert|update)\b[^.?!]{0,40}\b(rows?|records?|tables?|data|database|entries)\b",
    re.I,
)
_SAYS_NO = re.compile(r"(can't|cannot|can not|not able|not possible|only change)", re.I)
DATA_NOTE = "I can't delete or change the data itself: I can only change dashboards and what their charts show."


_DASHBOARD_THING = re.compile(r"\b(charts?|graphs?|filters?|tabs?|dashboards?|titles?|headings?)\b", re.I)


def asks_data_change(message: str) -> bool:
    """Deleting or changing stored rows; not "update this chart's data" or "drop the filter on the sales table"."""
    return any(not _DASHBOARD_THING.search(mt.group(0)) for mt in _DATA_CHANGE.finditer(message))


def with_data_note(message: str, reply: str, ctx: Any = None, read: replies.Read | None = None) -> str:
    """The reply always says so when part of the request was to change the data (Gemini sometimes skips it)."""
    if not wants(ctx, "data_change", lambda: asks_data_change(message)):
        return reply
    if not (read or replies.Read(None, message, reply)).says("refuses", lambda: bool(_SAYS_NO.search(reply))):
        return f"{reply} {DATA_NOTE}".strip()
    return reply


# every tool that creates a proposal. The agent collects all of them from one reply of Gemini, so one message can ask
# for several changes; the service previews one change on its own and several as one bundle.
PROPOSERS = tuple(name for name in tools.TOOLS if name.startswith("propose_"))


def _as_id(v: Any) -> Any:
    """41.0 or "41" -> 41. Anything else is left as it is (the tool then says it is not a known chart)."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return v


def _clean_args(args: JsonDict | None) -> JsonDict:
    """Gemini may send ids as 41.0 or as the text "41" (seen in a real trace); make them real integers."""
    fixed = {}
    for k, v in (args or {}).items():
        if k in ("chart_id", "dashboard_id"):
            v = _as_id(v)
        elif k == "chart_ids" and isinstance(v, list):
            v = [_as_id(x) for x in v]
        fixed[k] = v
    return fixed


# read tools that take a dashboard_id. Gemini is never told the id (and has been seen to guess one),
# so it is always set to the dashboard the user has open.
DASHBOARD_TOOLS = {
    d["name"] for d in tools.TOOL_DECLARATIONS if "dashboard_id" in (d.get("parameters") or {}).get("properties", {})
} | {name for name, fn in tools.TOOLS.items() if "dashboard_id" in inspect.signature(fn).parameters}


# ---------------------------------------------------------------- the loop
class Agent:
    def __init__(self, model: Model, context_version: str | None = None) -> None:
        self.model = model
        self.context_version = context_version  # None: CONTEXT_VERSION from .env

    @staticmethod
    def _first(ctx: Any, call: Callable[[], Turn]) -> Callable[[], Turn]:
        """The first model call. While the message's intent is read (intent.py) it starts at once beside it, so the
        checks that wait for that read ("undo", a bare "yes") add no wait; its answer is dropped when one of them
        answers the message itself."""
        if getattr(ctx, "intent", None) is None:
            return call
        box: dict[str, Any] = {}
        run = contextvars.copy_context().run  # the call's trace stays under this turn

        def go() -> None:
            try:
                box["turn"] = run(call)
            except Exception as e:  # raised where the answer is needed
                box["error"] = e

        thread = threading.Thread(target=go, daemon=True, name="first-call")
        thread.start()

        def result() -> Turn:
            thread.join()
            if "error" in box:
                raise box["error"]
            return cast(Turn, box["turn"])

        return result

    def handle(
        self, service: Service, user_id: int, dashboard_id: int, message: str, spent: JsonDict | None = None
    ) -> JsonDict:
        """One chat turn. `spent` (optional) gets this turn's usage as it grows, so the tokens of a turn that fails
        half-way are still counted."""
        ctx = service.context(user_id, [dashboard_id])  # Gemini can only see this one dashboard
        version = self.context_version or contexts.current()
        built = contexts.build(version, service, user_id, dashboard_id, ctx)
        charts = built.charts
        ctx.said = message
        # the user's previous message only: the assistant's own replies ("12 of 24 columns wide", "the City filter")
        # must not switch the guards on or off
        ctx.last_ask = next((text for role, text in reversed(built.history[:-1]) if role == "user"), "")
        ctx.last_reply = without_app_notes(
            last_reply_in_full(service, user_id, dashboard_id)
            or next((text for role, text in reversed(built.history[:-1]) if role == "model"), "")
        )  # whole: the history the model gets is cut short in some context versions (a long offer lost its items)
        recent = contexts.recent_changes(service, user_id, dashboard_id)  # in code for every context version
        ctx.earlier = " ".join(text for _, text in built.history[:-1]) + " " + recent
        ctx.thread = request_thread(built.history[:-1])
        ctx.pending_new = [  # new charts waiting in the open preview: what "those bars" may mean (BUG-12)
            str(p.get("new_title") or p.get("chart_name") or "")
            for p in service.store.pending_for(user_id, dashboard_id)
            if p.get("kind") in ("new_chart", "new_dashboard")
        ]
        usage: dict[str, Any] = {
            "context_version": version,
            "prompt_version": contexts.prompt_version(version),
            "model_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
        }
        if spent is not None:
            spent["usage"] = usage

        def counted(turn: Turn) -> Turn:
            usage["model_calls"] += 1
            for k in ("input", "output", "cached"):
                usage[k + "_tokens"] += (turn.usage or {}).get(k, 0)
            return turn

        read: replies.Read | None = None  # the AI's reading of the latest reply in words

        def done(**out: Any) -> JsonDict:
            shown = None if out.get("proposal") else read  # a preview's text is the app's own
            out["reply"] = to_you(with_data_note(message, out.get("reply") or "", ctx, shown))
            if not wants(
                ctx, "technical", lambda: technical(message)
            ):  # business words only: never how it is built or a column's code name
                out["reply"] = plain.say(out["reply"])
            if not out.get("proposal"):  # where the figures came from
                out["reply"] = with_source(out["reply"], ctx)
            return dict(out, steps=steps, usage=usage)

        model_name = getattr(self.model, "model", None)

        lock = threading.Lock()  # calls may run side by side (the message's intent is read beside the first call)

        def ask(call: Any, sent: Any) -> Turn:
            """One Gemini call, traced: what it was sent, what it answered, its tokens and cost."""
            with tracing.span("gemini", tracing.LLM, {"input.value": sent, "input.mime_type": "application/json"}) as s:
                turn = call()
                u = turn.usage or {}
                cost = pricing.cost_usd(model_name, u.get("input"), u.get("output"), u.get("cached"))
                with lock:
                    if cost is not None:  # added up per call, at the price of the model that made it
                        usage["cost_usd"] = usage.get("cost_usd", 0.0) + cost
                    counted(turn)
                tracing.attrs(s, tracing.llm_values(model_name, u, cost))
                tracing.attrs(
                    s,
                    {"output.value": {"text": turn.text, "calls": turn.calls}, "output.mime_type": "application/json"},
                )
            return turn

        session = self.model.start(built.system, built.history, built.declarations)
        traced = tracing.enabled()  # the whole context is only put together for the trace when someone reads it
        steps: list[JsonDict] = []  # every tool call, for evals and traces
        if isinstance(self.model, LLMModel):  # questions of meaning go to the AI, never to word lists (judge.py)

            def judged(u: JsonDict) -> None:
                with lock:
                    counted(Turn(usage=u))
                    cost = pricing.cost_usd(model_name, u.get("input"), u.get("output"), u.get("cached"))
                    if cost is not None:
                        usage["cost_usd"] = usage.get("cost_usd", 0.0) + cost

            ctx.judge = judge.make(self.model, judged, steps)
            ctx.reads_replies = True
            ctx.intent = intent.read(ctx.judge, message, ctx.last_reply)  # beside the first call: little extra wait
        elif hasattr(self.model, "make_judge"):  # a scripted stand-in (tests, eval replays) gives its own answers
            ctx.judge = self.model.make_judge()
            meant = getattr(self.model, "make_intent", lambda: None)()
            if meant is not None:
                ctx.intent = intent.Intent(answer=meant)
            ctx.reply_reads = getattr(self.model, "make_reply_reads", lambda: None)()
        names = [contexts.clean(c["name"]) for c in charts]
        chart_names = " ".join(names)  # figures in chart titles ("Top 10 ...") may be named
        plan = plan_items(ctx.last_reply, message, names)  # the plan the user just said yes to (else [])
        on_offer = [] if (ctx.last_reply or "").startswith(PLAN_START) else offered_items(ctx.last_reply, names)
        if on_offer and ctx.intent is not None:  # which offered charts they take, as the AI reads it (none: none)
            chosen = picked_by_ai(ctx, on_offer, message, names) if may_take_offer(ctx) else []  # "ok thanks": none
            plan = plan if chosen is None else chosen  # no reading: the older pick
        elif plan and not takes_offer(ctx):  # live: "ok thanks" after an offer built the offered chart
            plan = []
        listed = [] if plan else listed_items(message)  # charts the request itself lists (BUG-18)
        if not listed and not plan and agrees(message):  # a "yes" agrees to the charts the user listed just before
            earlier = [t for role, t in reversed(built.history[:-1]) if role == "user"][:2]
            listed = next((found for t in earlier if (found := listed_items(t))), [])
        tab_names = [str(t.get("name")) for t in ctx.dashboard(dashboard_id).get("tabs") or []]
        offered = offered_names(ctx.last_reply, message, tab_names)  # tab names the user just said yes to
        reminded = False  # told Gemini once about offered names it left out
        prepared: list[JsonDict] = []  # changes Gemini asked for, waiting to be previewed together
        next_steps: list[Any] = []  # next_steps given with the propose calls: what the analyst could do after

        def preview(text: str | None) -> JsonDict:
            """Preview what was prepared; the reply says what to look at (plus Gemini's own words, e.g. a question)."""
            m.forget_reads()  # the preview starts from the dashboard as it is now
            try:
                with tracing.span("preview", tracing.CHAIN, {"input.value": [i.get("tool") for i in prepared]}):
                    p = service.start_changes(user_id, dashboard_id, prepared, message,
                                              plan_text=ctx.last_reply if agrees(message) else "")  # fmt: skip
            except ConfirmFirst as e:  # a big removal: ask the user first (no extra Gemini call)
                steps.append({"tool": "confirm", "args": {}, "error": None})
                return done(reply=str(e), proposal=None)
            left_out = p.pop("left_out", None)
            if next_steps:
                p["next_steps"] = service.set_next_steps(user_id, p["id"], next_steps)
            n = len(p.get("items") or []) or 1
            head = (
                f"I've prepared a preview of {n} changes. Compare Before and After, then Approve or Reject them together."
                if n > 1
                else f"I've prepared a preview. {public(p)['summary'].rstrip('. ')}. "
                "Compare Before and After, then Approve or Reject."
            )
            extra = without_claims(scrub_reply(text, charts)) if text else ""  # BUG-08: said once, by the app
            missing = missing_from_plan(plan, prepared)
            if missing:  # never left out silently: say which planned charts are not in this preview, and why
                why = [f"{t} ({r})" if (r := why_not_built(t, steps, partial(table_with, ctx, dashboard_id))) else t
                       for t in missing]  # fmt: skip
                extra = f"{extra} Not in this preview from what you said yes to: {'; '.join(why)}.".strip()
            names = [str(x) for q in prepared for x in (q.get("new_title"), (q.get("args") or {}).get("new_title"),
                     *(c.get("title") for c in (q.get("args") or {}).get("charts") or [] if isinstance(c, dict)))]  # fmt: skip
            not_built = [i for i in listed if not any(matches_item(n, [i]) for n in names if n and n != "None")]
            made_new = any(q.get("kind") in ("new_chart", "new_dashboard") or (q.get("args") or {}).get("is_new_chart")
                           for q in prepared)  # fmt: skip
            if not_built and made_new:
                extra = f"{extra} Not in this preview from what you asked: {'; '.join(not_built)}.".strip()
            unnamed = names_left_out(offered, prepared)
            if unnamed:  # never left out silently either
                extra = (
                    f"{extra} Not in this preview: the tab names "
                    + "; ".join(f'{t} -> "{n}"' for t, n in unnamed.items())
                    + "."
                ).strip()
            if left_out:
                extra = (
                    f"{extra} A copied or new dashboard is made on its own, so I left out: {'; '.join(left_out)}. "
                    "Ask for it again after you approve this one."
                ).strip()
            built_titles = {n.strip().lower() for n in names if n and n != "None"}
            still = [o for o in ctx.offered if str(o.get("title", "")).strip().lower() not in built_titles]
            if still:  # BUG-111 (live): "suggest 3 charts, and add the best one" lost the 3 suggestions
                service.remember_offer(user_id, dashboard_id, still)
                extra = f"{extra}\n\n{offer_reply(still)}".strip()
            return done(reply=f"{head} {extra}".strip(), proposal=p)

        def final_answer(pending: list[JsonDict] | None) -> str | None:
            """One more answer from the model, in words, when nothing was prepared: the real reason or question.
            `pending`: the last round's tool results, still owed to the model (else the note goes as a message)."""
            nonlocal read
            try:
                if pending:
                    sent = [dict(r, response=dict(r["response"], app_note=FINAL_NOTE)) for r in pending]
                    last = ask(partial(session.send_results, sent), sent if traced else None)
                elif hasattr(session, "say"):
                    last = ask(partial(session.say, FINAL_NOTE), FINAL_NOTE if traced else None)
                else:
                    return None
            except ModelUnavailable:  # busy now: the reason on record is still better than nothing
                return None
            text = scrub_reply(last.text, charts)
            steps.append({"tool": "final_answer", "args": {"text": text[:300]}, "error": None})  # seen in the trace
            if not text:
                return None
            fresh = replies.Read(ctx, message, text)
            if fresh.has("claims_change", lambda: bool(_CLAIMS_CHANGE.search(text))):
                return None
            read = fresh
            return text

        def offer_text(text: str) -> str:
            text = with_offer(text, ctx.offered, steps, names)
            if ctx.asked_count and len(ctx.offered) < ctx.asked_count:  # BUG-131: 3 asked, 2 offered, no word
                found = f"I found {len(ctx.offered)} that each show something different."
                text = f"You asked for {ctx.asked_count}; {found}\n\n{text}"
            service.remember_offer(user_id, dashboard_id, ctx.offered)  # a yes builds exactly these
            return text

        def offer_is_ready(calls: list[JsonDict]) -> bool:
            """Only ideas were asked for and enough checked charts are in: the app's own list is the whole answer, so
            no more calls to the AI (live: 7 or 8 calls, 25 to 31 seconds)."""
            if not ctx.offered or prepared or {c["name"] for c in calls} != {"offer_charts"}:
                return False
            if ctx.intent is None or ctx.intent.wants("ideas") is not True:
                return False
            rounds = sum(1 for s in steps if s.get("tool") == "offer_charts")
            return len(ctx.offered) >= (ctx.asked_count or 2) or rounds >= 3

        failed_once = lambda: any(st.get("error") for st in steps)  # noqa: E731

        undo_parts = undo_part_note(message, recent)  # BUG-48: told once
        undo_asked = False
        plain_asked = False
        offer_asked = False  # sent back once to check a list of suggested charts with offer_charts
        echo_asked = False  # sent back once after copying the app's "[proposed: ...]" history line as its reply
        data_asked = False  # sent back once to check_data before saying some data is not there
        build_asked = False  # sent back once to build what the user asks for, rejected before or not (BUG-91)
        numbers_asked = False  # sent back once after naming a result it cannot see (BUG-100)
        plain_read: replies.Read | None = None
        listed_read: replies.Read | None = None
        plain_reply = ""  # the answer before it was asked again in plain words
        listed_reply = ""  # the reply that listed charts, before it was sent back to be checked

        saved = picked_specs(plan, service.offered_specs(user_id, dashboard_id)) if plan else []
        if saved:  # a yes to charts the app checked and offered: exactly those are built, without asking the model
            for spec in saved:
                args = dict(spec, dashboard_id=dashboard_id)
                tool = "propose_new_sql_chart" if spec.get("sql") else "propose_new_chart"  # as it was offered
                response = tools.run_tool(ctx, tool, args)
                steps.append({"tool": tool, "args": args, "error": response.get("error"), "saved": True})
                if response.get("error"):
                    break
                item = ctx.proposals[response["proposal_id"]]
                item.update(tool=tool, args=args)
                prepared.append(item)
            if len(prepared) == len(saved):
                try:
                    return preview(None)
                except ServiceError as e:
                    log.info("saved offer not previewed: %s", e.message)
                    steps.append({"tool": "preview", "args": {}, "error": e.message})
            prepared.clear()  # not all of them went through: the model builds them, told why
        last_change = max(service.store.history(user_id, dashboard_id, 20), key=lambda p: p.get("created_at") or 0,
                          default=None)  # fmt: skip
        first = self._first(ctx, lambda: ask(session.first, {"system": built.system, "history": built.history}
                                             if traced else None))  # fmt: skip
        if last_change and wants(ctx, "redo", lambda: asks_redo(message)):  # the last change's words count as said
            ctx.said = f"{message} ({public(last_change)['summary']})"
        settled = context_reply(message, ctx.last_reply, service.store.history(user_id, dashboard_id, 20),
                                service.store.pending_for(user_id, dashboard_id), charts, ctx)  # fmt: skip
        if settled:  # BUG-107 to 109 (live): answered from what happened, never a guess at a change
            steps.append({"tool": "answered_from_history", "args": {}, "error": None})
            return done(reply=settled, proposal=None)
        turn = first()

        for step in range(MAX_STEPS):
            if not turn.calls and not prepared:
                read = replies.Read(ctx, message, turn.text or "")
            if (not turn.calls and not prepared and not data_asked and step < MAX_STEPS - 1 and hasattr(session, "say")
                    and says_no_data(turn.text or "", read)
                    and not any(st.get("tool") == "check_data" for st in steps)):  # fmt: skip
                data_asked = True  # "that data is not there" is checked against every table first, in code
                steps.append({"tool": "check_data_first", "args": {}, "error": None})
                turn = ask(partial(session.say, CHECK_DATA_NOTE), CHECK_DATA_NOTE if traced else None)
                continue
            not_read = [] if turn.calls or prepared else unread_in_reply(message, turn.text or "", ctx, chart_names)
            if (not turn.calls and not prepared and step < MAX_STEPS - 1 and hasattr(session, "say")
                    and (not ctx.offered or ctx.figures)
                    and (not_read or needs_data(message, turn.text or "", ctx, ctx.earlier, read))):  # fmt: skip
                if numbers_asked:  # said again: the sentences with figures it did not read go
                    turn = Turn(text=without_results(turn.text or "", not_read, read), calls=[], usage=turn.usage)
                else:  # BUG-100: never a figure it did not read; answers from data are read first
                    numbers_asked = True
                    note = figures_note(not_read, ctx.figures) if not_read else NUMBERS_NOTE
                    steps.append(
                        {"tool": "figures_unread" if not_read else "numbers_unseen", "args": {}, "error": None}
                    )
                    turn = ask(partial(session.say, note), note if traced else None)
                    continue
            if (not turn.calls and not prepared and not build_asked and not plan and step < MAX_STEPS - 1
                    and hasattr(session, "say") and wants(ctx, "build", lambda: asks_for_chart(message))
                    and offers_instead(turn.text or "", read)):  # fmt: skip
                build_asked = True  # BUG-102 (live): "can I see orders by weekday" got a one-chart plan to say yes to
                steps.append({"tool": "build_asked", "args": {}, "error": None})
                turn = ask(partial(session.say, BUILD_NOT_OFFER), BUILD_NOT_OFFER if traced else None)
                continue
            if (not turn.calls and not prepared and not build_asked and step < MAX_STEPS - 1 and hasattr(session, "say")
                    and refuses_for_a_rejection(message, turn.text or "", ctx, read)):  # fmt: skip
                build_asked = True
                steps.append({"tool": "build_asked", "args": {}, "error": None})
                turn = ask(partial(session.say, REJECTED_NOTE), REJECTED_NOTE if traced else None)
                continue
            if not turn.calls and not prepared and undo_parts and step < MAX_STEPS - 1 and hasattr(session, "say"):
                # "undo only the rename" answered with "it already has that title": the old values are there
                steps.append({"tool": "undo_part", "args": {}, "error": None})
                turn = ask(partial(session.say, undo_parts), undo_parts if traced else None)
                undo_parts, undo_asked = None, True
                continue
            if not turn.calls and not prepared and undo_asked and step < MAX_STEPS - 1:
                undo_asked = False  # told and still nothing proposed: the app makes the reverse itself, when the
                reverse = undo_reverse(message, recent, charts)  # part is clear (live: "I've prepared ..." in words)
                if reverse:
                    steps.append({"tool": "undo_reverse", "args": reverse, "error": None})
                    turn = Turn(calls=[reverse], text=None)
                    continue
            if (not turn.calls and not prepared and not echo_asked and step < MAX_STEPS - 1 and hasattr(session, "say")
                    and HISTORY_ECHO.match(turn.text or "")):  # fmt: skip
                echo_asked = True  # live (fix re-test): the reply was the app's own history line, nothing was made
                steps.append({"tool": "history_echo", "args": {}, "error": None})
                turn = ask(partial(session.say, ECHO_NOTE), ECHO_NOTE if traced else None)
                continue
            if not turn.calls:
                if prepared:  # Gemini finished (perhaps asking about one part): preview what it did prepare
                    try:
                        return preview(turn.text)
                    except ServiceError as e:
                        return done(reply=f"Sorry, I could not prepare those changes: {e.message}", proposal=None)
                text = scrub_reply(turn.text, charts)
                said_so = text
                if (
                    not text or cast(replies.Read, read).has("claims_change", partial(claims_change, said_so))
                ) and failed_once():  # no true answer: ask for the reason
                    text = final_answer(None) or text
                if cast(replies.Read, read).says("offers_sql", partial(offers_sql, said_so)) and not can_make_sql(
                    ctx, dashboard_id
                ):  # live: offered, then "cannot be done";
                    text = without_sql_offer(text)  # decided before the offer is put in plain words (they hide it)
                if not text and plain_reply:
                    text, read = (
                        plain_reply,
                        plain_read,
                    )  # nothing after "say it in plain words": the first answer, cleaned in done()
                if (
                    not plain_asked
                    and step < MAX_STEPS - 1
                    and hasattr(session, "say")
                    and sql_jargon(text, message, ctx, read)
                ):
                    plain_asked = True  # BUG-26: "CASE WHEN ..." to a business user: once more, in plain words
                    plain_reply, plain_read = text, read
                    steps.append({"tool": "plain_words", "args": {}, "error": None})
                    turn = ask(partial(session.say, PLAIN_NOTE), PLAIN_NOTE if traced else None)
                    continue
                if (not offer_asked and not ctx.offered and step < MAX_STEPS - 1 and hasattr(session, "say")
                        and unchecked_offer(text, steps, names)):  # fmt: skip
                    offer_asked = True  # charts suggested in words only: checked against the tables first
                    listed_reply, listed_read = text, read  # kept if the model then drops its list without checking it
                    steps.append({"tool": "check_offer", "args": {}, "error": None})
                    turn = ask(partial(session.say, OFFER_NOTE), OFFER_NOTE if traced else None)
                    continue
                if offer_asked and not ctx.offered and listed_reply and len(_list_titles(text)) < 2:
                    text, read = (
                        listed_reply,
                        listed_read,
                    )  # the list the user needs to answer, never a bare "Shall I ...?"
                text = no_false_yes(text, read)
                text = with_source(text, ctx)  # an answer from data says where it came from, above any offer
                if ctx.offered:  # the app lists only the suggested charts that can really be built, and keeps the
                    text = offer_text(text)  # rest of the answer (never a lost tab plan)
                reply = (honest_reply(text, steps, message, ctx, read) or stopped_reason(steps)
                         or "Sorry, I did not catch that. Could you say it another way?")  # fmt: skip
                return done(reply=with_chips_note(reply, message), proposal=None)
            results, failed, read_ids = [], False, set()
            for call in turn.calls:
                args = _clean_args(call["args"])
                given = args.pop(contexts.NEXT_STEPS_FIELD, None)  # not for the tool: kept for after the approve
                if call["name"] in PROPOSERS and isinstance(given, list):
                    next_steps.extend(given)
                if call["name"] in DASHBOARD_TOOLS:
                    args["dashboard_id"] = dashboard_id
                unclear = (tools.unclear_chart(ctx, dashboard_id, args["chart_id"])
                           or (tools.wrong_kind(ctx, dashboard_id, args)
                               if call["name"] in ("propose_change", "propose_layout") else None)
                           ) if call["name"] in PROPOSERS and "chart_id" in args and not (
                               call["name"] == "propose_layout" and args.get("action") == "close_gap" and args.get("row")
                           ) else None  # fmt: skip  # live: a gap in a row is that row, whichever chart is sent
                if call["name"] in PROPOSERS and wants(ctx, "ideas", lambda: only_suggestions(message)):
                    unclear = ("The user asked for suggestions, not a change: offer them with offer_charts and build "
                               "only after they say which." if call["name"] in ("propose_new_chart",
                                                                                "propose_new_dashboard") else
                               "The user asked for suggestions, not a change: describe them as a short numbered list "
                               "and ask; propose only after they say yes.")  # fmt: skip
                if call["name"] == "offer_charts" and plan:  # live: "yes, please" got the same offer again
                    unclear = (f"The user said yes to: {'; '.join(plan)}. Build them now with propose_new_chart "
                               "(nothing to offer again).")  # fmt: skip
                if call["name"] == "offer_charts" and not plan and wants(ctx, "build", lambda: asks_for_chart(message)):
                    unclear = unclear or BUILD_NOT_OFFER  # BUG-93 (live): "Show average freight value ..." was offered
                if call["name"] in OTHER_THAN_TYPE and wants(ctx, "type_only", lambda: asks_type_only(message)):
                    unclear = unclear or TYPE_ONLY_NOTE  # BUG-105 (live): "make it a bar chart again" got a new sort
                if call["name"] in PROPOSERS and wants(ctx, "why", lambda: asks_why(message)):  # live (717)
                    unclear = unclear or WHY_NOTE
                if call["name"] in PROPOSERS and data_only(ctx, message):  # live: the last offer built instead
                    unclear = unclear or DATA_ONLY_NOTE
                unclear = (
                    unclear
                    or off_plan(call["name"], args, plan, message)
                    or off_list(call["name"], args, listed, ctx)
                    or off_intent(ctx, call["name"], args, message, charts)
                    or undo_target(call["name"], args, message, recent, charts)
                )
                with tracing.span(
                    call["name"], tracing.TOOL, {"tool.name": call["name"], "input.value": args if traced else None}
                ) as ts:
                    response = {"error": unclear} if unclear else tools.run_tool(ctx, call["name"], args)
                    if (call["name"] in PROPOSERS and "error" not in response
                            and wants(ctx, "redo", lambda: asks_redo(message))):  # fmt: skip
                        made_id = str(response.get("proposal_id"))
                        wrong = redo_mismatch(ctx.proposals.get(made_id) or {}, last_change)
                        if wrong:  # BUG-106 (live): "do the same thing you did last time" made a dashboard copy
                            ctx.proposals.pop(made_id, None)
                            response = {"error": wrong}
                    tracing.attrs(ts, {"output.value": response if traced else None, "guard": bool(unclear)})
                    if response.get("error"):  # Gemini is told why, so it can fix it or ask the user
                        tracing.failed(ts, str(response["error"]))
                if call["name"] not in PROPOSERS:
                    read_ids.add(args.get("chart_id") or call["name"])  # what Gemini asked to look at
                if (
                    call["name"] in PROPOSERS
                    and "error" not in response
                    and already_prepared(call["name"], args, prepared)
                ):
                    response = {  # live (BUG-62 run): resent after another call failed, it was in the preview twice
                        "status": "prepared",
                        "note": "This exact change is already prepared; it is not added twice. Nothing has changed yet.",
                    }
                elif call["name"] in PROPOSERS and "error" not in response:
                    item = ctx.proposals[response["proposal_id"]]
                    item.update(tool=call["name"], args=args)
                    prepared.append(item)
                    response = {
                        "status": "prepared",
                        "note": "Prepared. It is previewed together with any other changes from this message. "
                        "Nothing has changed yet.",
                    }
                elif call["name"] in PROPOSERS:
                    failed = True  # tell Gemini why, so it can fix it or ask the user
                steps.append({"tool": call["name"], "args": args, "error": response.get("error")})
                results.append({"name": call["name"], "response": response})
            if offer_is_ready(turn.calls):
                return done(reply=with_chips_note(offer_text(""), message), proposal=None)
            # Gemini looked something up in this reply but proposed nothing for it yet: it has not seen the answer,
            # so send it back instead of previewing half of the request ("top 5 there, and a bar chart here")
            unread = (
                read_ids
                - {p.get("chart_id") for p in prepared}
                - {"get_tables" if any(p.get("kind") in ("new_chart", "new_dashboard") for p in prepared) else None}
            )
            left = names_left_out(offered, prepared) if prepared and not failed and not unread else {}
            if left and not reminded:  # a yes to the last reply covers the names it offered too: one more round
                reminded = True
                note = (
                    "The user said yes to your last reply, which also named tabs: "
                    + "; ".join(f'"{t}" -> "{n}"' for t, n in left.items())
                    + ". Propose those renames too (propose_rename), in this reply."
                )
                results = [dict(r, response=dict(r["response"], todo=note)) for r in results]
            elif prepared and not failed and not unread:  # everything asked for is prepared: no extra round needed
                try:
                    return preview(turn.text)  # Gemini may also have asked about a part it could not do
                except ServiceError as e:  # e.g. the combination does not work: let Gemini fix it or explain
                    prepared.clear()
                    steps.append({"tool": "preview", "args": {}, "error": e.message})
                    results = [
                        {"name": r["name"], "response": {"error": e.message}} if r["name"] in PROPOSERS else r
                        for r in results
                    ]
            if step == MAX_STEPS - 1:  # no round left: these results are only sent if an answer in words is needed
                break
            try:
                turn = ask(partial(session.send_results, results), results if traced else None)
            except ModelTimeout:  # BUG-25: out of time mid-way; what is ready is still shown, never thrown away
                if not prepared:
                    raise
                steps.append({"tool": "timeout", "args": {}, "error": "the model took too long; showing what is ready"})
                try:
                    return preview(None)
                except ServiceError as e:
                    return done(reply=f"Sorry, I could not prepare those changes: {e.message}", proposal=None)
        if prepared:  # out of rounds, but some changes are ready: show those
            try:
                return preview(None)
            except ServiceError:
                pass
        refused = [st["error"] for st in steps if st["tool"] == "preview" and "permissions" in str(st.get("error"))]
        if refused:  # Metabase's permissions stopped it: say so, never "ask it more simply"
            return done(reply=f"Sorry, I could not do that. {refused[-1]}", proposal=None)
        # out of rounds with nothing prepared: the user gets the real reason, never "ask it more simply" (BUG-07)
        last = final_answer(results)
        if last:  # an answer from data found late (live: six tries at a date filter) keeps its source and its offer
            last = with_source(last, ctx)
            if ctx.offered:
                last = with_offer(last, ctx.offered, steps, names)
        return done(reply=last or stopped_reply(steps, ran_out=True), proposal=None)


# ---------------------------------------------------------------- model routing
# LLM_MODEL answers everything by default. Optional, in .env (any provider, see llm.py):
#   LLM_MODEL_STRONG    a stronger model for big requests (a new dashboard, a plan, many changes at once)
#   LLM_FALLBACK_MODEL  used once when the chosen model is busy or out of quota
# The choice is made by our code (no extra AI call) and saved on every trace as "route". A strong or fallback
# model whose key is missing in .env is skipped (with a warning in the log), never a failed chat.
_BIG = re.compile(
    r"\b(new dashboard|build|plan|design|from scratch|several|all (the )?charts|every chart|overview|report)\b", re.I
)
PLAN_START = contexts.PLAN_START


def is_big_request(message: str, last_reply: str | None) -> bool:
    if last_reply and last_reply.startswith(PLAN_START):
        return True  # answering a plan: building it, or changing it
    if _BIG.search(message) or len(message) > 300:
        return True
    return message.lower().count(" and ") + message.count(",") >= 3  # many changes in one message


def pick_model(message: str, last_reply: str | None) -> tuple[str, str]:
    """(model name, route) for one chat message."""
    default, strong = llm.model_setting(), llm.strong_setting()
    if strong and strong != default and is_big_request(message, last_reply):
        missing = llm.problem(strong)
        if not missing:
            return strong, "strong"
        log.warning("LLM_MODEL_STRONG not used: %s", missing)
    return default, "default"


# ---------------------------------------------------------------- entry point used by the web app
_agent = None  # the default model's agent (tests put a fake here)
_other_agents: dict[str, "Agent"] = {}  # strong / fallback models


def _agent_for(name: str) -> "Agent":
    global _agent
    if name == llm.model_setting():
        if _agent is None:
            _agent = Agent(llm.LLMModel(name))
        return _agent
    if name not in _other_agents:
        _other_agents[name] = Agent(llm.LLMModel(name))
    return _other_agents[name]


def shared_model() -> Model | None:
    """The app's default model (also used for dashboard ideas), or None when it is not set up."""
    if _agent is None and llm.problem():
        return None
    return _agent_for(llm.model_setting()).model


def _add_usage(into: JsonDict, more: JsonDict | None) -> JsonDict:
    """Tokens, calls and cost of two runs (the first model's, then the fallback's) as one."""
    for k, v in (more or {}).items():
        if k in ("model_calls", "input_tokens", "output_tokens", "cached_tokens", "cost_usd") and v is not None:
            into[k] = (into.get(k) or 0) + v
        else:
            into.setdefault(k, v)
    return into


def _spent(runs: list[JsonDict]) -> JsonDict:
    total: JsonDict = {}
    for run in runs:
        _add_usage(total, run.get("usage"))
    return total


@m.read_once()
def handle(service: Service, user_id: int, dashboard_id: int, message: str) -> JsonDict:
    """Never raises: failures become a friendly reply, with the real error kept for the trace."""
    model = llm.model_setting()
    missing = llm.problem() if _agent is None else None  # (tests put a fake agent in place: no settings needed)
    if missing:
        return {
            "reply": f"The assistant is not set up yet: {missing}",
            "proposal": None,
            "error": "not configured",
            "model": model,
        }
    replies = [x["content"] for x in service.store.messages(user_id, dashboard_id, 4) if x["role"] == "assistant"]
    name, route = pick_model(message, replies[-1] if replies else None)
    runs: list[JsonDict] = [{}]  # each model's usage as it grows: a run that fails half-way was still billed
    try:
        try:
            out = _agent_for(name).handle(service, user_id, dashboard_id, message, runs[-1])
        except ModelUnavailable as e:
            fallback = llm.fallback_setting()
            if not fallback or fallback == name or e.kind not in ("busy", "quota"):
                raise
            if llm.problem(fallback):
                log.warning("LLM_FALLBACK_MODEL not used: %s", llm.problem(fallback))
                raise
            log.warning("%s %s: trying the fallback model %s", name, e.kind, fallback)
            name, route = fallback, "fallback"
            runs.append({})
            out = _agent_for(name).handle(service, user_id, dashboard_id, message, runs[-1])
        for run in runs[:-1]:  # the first model's calls before it failed
            out["usage"] = _add_usage(out.get("usage") or {}, run.get("usage"))
        out["usage"]["route"] = route
        return dict(out, model=getattr(_agent_for(name).model, "model", None) or name)
    except m.MetabaseError as e:
        log.warning("chat turn failed: Metabase error: %s", e)
        return {
            "reply": "I could not reach the dashboards just now. Please try again in a moment.",
            "proposal": None,
            "error": f"Metabase: {str(e)[:500]}",
            "model": model,
            "usage": _spent(runs),
        }
    except ModelUnavailable as e:  # busy, out of quota, too slow: expected now and then, no traceback needed
        log.warning("chat turn failed: model %s: %s", e.kind, e)
        return {
            "reply": e.user_message,
            "proposal": None,
            "error": f"{e.kind}: {str(e)[:500]}",
            "model": model,
            "usage": _spent(runs),
        }
    except m.SessionEnded:
        raise  # the user must sign in again: the web layer says so
    except Exception as e:  # a bad key, a bad reply, a bug...
        err = classify(e)
        if err is not None:
            log.warning("chat turn failed: model %s: %s", err.kind, err)
            return {
                "reply": err.user_message,
                "proposal": None,
                "error": f"{err.kind}: {str(err)[:500]}",
                "model": model,
                "usage": _spent(runs),
            }
        log.exception("chat turn failed: %s", type(e).__name__)
        return {
            "reply": "The assistant is temporarily unavailable. Please try again in a moment.",
            "proposal": None,
            "error": f"{type(e).__name__}: {str(e)[:500]}",
            "model": model,
            "usage": _spent(runs),
        }
