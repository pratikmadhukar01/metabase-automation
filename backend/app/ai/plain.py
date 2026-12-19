"""Words a person reads.

Tool errors are written for the AI ("Say so plainly; ... propose_query still work"). Where one reaches a person
directly (developer tools, the "could not prepare" reply), only its sentences about the dashboard are shown (BUG-44).

The user is a business reader: they never see how a chart is built (SQL, the query builder, joins) or a column's
code name ("order_purchase_timestamp"); Metabase's own display names stand in ("Order Purchase Timestamp"), so this
works for any schema."""

import re
from collections.abc import Callable
from typing import Any

from app.ai.tools import tables as _tables

FOR_THE_MODEL = re.compile(
    r"\b(propose_\w+|get_\w+|list_\w+|run_\w+|tell the user|the user (did|does|has|wants|asked|said|may)|say so|"
    r"do not|ask them|ask the user|use exactly|"
    r"instead:|reply|offer|chart_ids?|chart_id|dashboard_id|new_value|together_with|is_new_chart|app_note)\b|\(add \"",
    re.I,
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"(])")
# a sentence that tells the AI what to do next ("Ask which slice ...", "Check each argument's type and try again")
_TO_THE_MODEL = re.compile(
    r"^\s*(ask|offer|tell|say|call|check each|pick|choose|retry)\b|\b(argument|try again)\b", re.I
)


def for_user(text: str, fallback: str = "That cannot be done here.") -> str:
    """The sentences of a tool error a person should read: those with no tool names or instructions to the AI."""
    kept = [s for s in _SENTENCE.split(str(text or "").strip())
            if s and not FOR_THE_MODEL.search(s) and not _TO_THE_MODEL.search(s)]  # fmt: skip
    out = " ".join(kept).strip()
    return say(out) or fallback


_CODE_NAME = re.compile(r"`?\b([A-Za-z][A-Za-z0-9]*(?:[._][A-Za-z0-9]+)+)\b`?")
_BACKTICK = re.compile(r"`([^`\n]{1,80})`")
_JOIN = re.compile(r",?\s*joining\s+([\w.]+)\s+on\s+[\w.]+\s*=\s*[\w.]+", re.I)
# the whole sentence, from its start (never half of one: "The chart is built using the query builder ..." left 'The')
_METHOD_SENTENCE = re.compile(r"(?:(?<=^)|(?<=[.!?\n]))\s*[^.!?\n]*\b(query[- ]builder|MBQL|native query)\b"
                              r"[^.!?\n]*[.!?]?", re.I | re.M)  # fmt: skip
_SQL_PHRASES: list[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]] = (
    [  # our own wording and the model's: the chart is what matters, not how it is made
        (
            re.compile(
                r"\b(?:as (?:noted|shown|listed|mentioned) in (?:the )?recent changes|according to (?:the )?recent "
                r"changes),?\s*(\w?)",
                re.I,
            ),  # the app's notes are not something the user sees
            lambda mt: mt[1].upper() if mt.start() == 0 or mt.string[: mt.start()].rstrip()[-1:] in ".!?\n" else mt[1],
        ),
        (
            re.compile(
                r"\b(?:the |our |my )?recent (?:changes|activity|history)(?: notes)? (?:showed|said|listed|noted|"
                r"says|shows|lists) (?:that (?=(?:you|it|this|these|the|a|an|they|we|i)\b))?",
                re.I,
            ),
            "",
        ),  # "the recent changes showed that X" -> "X"
        (re.compile(r" (?:in|from) (?:the |our |my )?recent (?:changes|activity|history)(?: notes)?\b", re.I), ""),
        (re.compile(r"\b(by )?you or someone else\b", re.I), r"\1you"),  # the chat and its changes are this user's own
        (re.compile(r",?\s*with its own SQL\b", re.I), ""),
        (re.compile(r"\bthe SQL query changes\b", re.I), "what the chart shows changes"),
        (re.compile(r"\b(a|an)\s+(custom\s+|new\s+)?SQL(-based)?\s+(chart|query|version)\b", re.I), r"a \2chart"),
        (re.compile(r"\b(the|this|its)\s+SQL(\s+query)?\b", re.I), r"\1 chart"),
        (re.compile(r",?\s*\b(using|with|in|via|through)\s+(a\s+)?(custom\s+)?SQL(\s+query)?\b", re.I), ""),
        (re.compile(r"\bSQL\s+(charts?)\b", re.I), r"\1"),
        (re.compile(r"\bscalar\b", re.I), "number"),  # Metabase's name for a number tile
        (re.compile(r"\bCount of rows\b"), "Number of records"),  # the query's own words for a count
        (re.compile(r"\bcount of rows\b"), "number of records"),
    ]
)


def names() -> dict[str, str]:
    """{code name: display name} for every table and column the user may see (cached with the table lists).
    {} when Metabase cannot be read: the text is then only cleaned of method words."""
    out: dict[str, str] = {}
    try:
        for db in _tables.databases(None):
            for t in _tables.tables_in(None, db):
                shown = str(t.get("display_name") or "").strip()
                if shown:
                    out.setdefault(t["name"].lower(), shown)
                    out.setdefault(_tables.plain_name(t), shown)
                for f in t.get("fields") or []:
                    if f.get("name") and f.get("display_name"):
                        out.setdefault(str(f["name"]).lower(), str(f["display_name"]))
    except Exception:  # noqa: BLE001 - wording only: never fail a reply for it
        return out
    return out


def _shown(code: str, known: dict[str, str]) -> str:
    low = code.lower()
    if low in known:
        return known[low]
    last = low.split(".")[-1]  # p.product_category_name, kaggle.products
    if last in known:
        return known[last]
    return " ".join(w.capitalize() for w in re.split(r"[._]", last) if w)


def say(text: Any, known: dict[str, str] | None = None) -> str:
    """The text a user reads: no build-method words, no code names. Text in double quotes (a chart's or tab's own
    title) is kept as it is."""
    s = str(text or "")
    if not s:
        return s
    known = names() if known is None else known
    s = _METHOD_SENTENCE.sub("", s).strip()  # whole sentences, quotes and all, before the quotes are set apart
    parts = re.split(r'("[^"\n]{0,200}")', s)
    return "".join(part if part.startswith('"') and part.endswith('"') and len(part) > 1 else _say(part, known)
                   for part in parts).strip()  # fmt: skip


def _say(s: str, known: dict[str, str]) -> str:
    s = _JOIN.sub(lambda mt: f", using {_shown(mt.group(1), known)}", s)
    for rx, to in _SQL_PHRASES:
        s = rx.sub(to, s)
    s = _BACKTICK.sub(lambda mt: _shown(mt.group(1), known) if _CODE_NAME.fullmatch(mt.group(1)) or
                      mt.group(1).lower() in known else mt.group(1), s)  # fmt: skip
    s = _CODE_NAME.sub(lambda mt: mt.group(0) if _is_number_or_file(mt.group(1)) else _shown(mt.group(1), known), s)
    return re.sub(r"[ \t]{2,}", " ", s).replace(" ,", ",").replace(" .", ".")


def _is_number_or_file(token: str) -> bool:
    """1.5, v2.1, index.html, e.g. are not code names."""
    return bool(re.fullmatch(r"v?\d[\d.]*|[a-z]\.[a-z]|e\.g|i\.e|.*\.(html|csv|xlsx?|pdf|png|jpg)", token, re.I))


def proposal_texts(p: dict, known: dict[str, str] | None = None) -> dict:
    """A public proposal with every text the user reads in business words."""
    known = names() if known is None else known
    out = dict(p)
    out["own_data"] = bool(out.get("new_sql")) or out.get("kind") == "sql"  # "a new chart with its own data"
    if out.get("kind") == "sql":  # old and new are the query itself: the user reads what changes, not the code
        out["old"] = "What the chart shows now"
        out["new"] = out.get("explain") or "What the chart shows changes"
    for k in ("old", "new", "summary", "explain"):
        if isinstance(out.get(k), str):
            if out.get("counted"):  # BUG-104: "Count of rows" is the number of the table's things
                out[k] = re.sub(r"\bCount of rows\b", f"Number of {out['counted']}", out[k])
            out[k] = say(out[k], known)
    if isinstance(out.get("warnings"), list):
        out["warnings"] = [say(w, known) for w in out["warnings"]]
    if isinstance(out.get("items"), list):
        out["items"] = [proposal_texts(i, known) for i in out["items"]]
    out.pop("new_sql", None)  # the front end never shows code to the user
    return out
