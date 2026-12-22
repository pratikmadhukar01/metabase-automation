"""Filter values checked against the real data (live fix re-test: "only credit card orders" became payment_mode =
"card" while the data says "Card", so the new chart was empty)."""

import unicodedata
from typing import Any

from app.core.types import JsonDict
from app.integrations import mbql
from app.integrations import metabase as m


def _bare(text: Any) -> str:
    """A value as typed by anyone: no accents, case or extra spaces ("sao paulo" is "São Paulo")."""
    flat = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return " ".join(flat.lower().split())


USER_WROTE = (
    "If one of these is what the user meant under another name or spelling (an old or local name, a short form, a "
    "typo), call again with that value and user_wrote set to what the user typed; the answer then says both. If none "
    "is the same thing, tell the user it is not there: never use a different one instead."
)


def _picked(ctx: Any, s: str, real: list[Any], label: str, said: str) -> tuple[Any, str]:
    """The data's value for a name it does not hold ("Bangalore" -> "Bengaluru"), as the judge reads the user's words,
    with their words for it; (None, "") when none is the same thing. Kept only when the value is real and the words
    are the user's. In the tool itself: a small question, not another round of the whole chat (live: timeouts)."""
    from app.ai import judge

    verdict = judge.ask(ctx, (
        f'The user wrote: "{getattr(ctx, "said", "")}". They mean the {label} "{s}", which is not in the data. The '
        f"data's {label} values: {', '.join(map(str, real[:80]))}. Is one of them the same thing under another name, "
        'spelling or short form? Answer {"value": "<exactly one of the values>", "user_wrote": "<their words for it>"} '
        'or {"value": null} when none is the same thing (a different place or thing never counts).'
    ))  # fmt: skip
    value = (verdict or {}).get("value")
    words = str((verdict or {}).get("user_wrote") or s)
    if value in real and (not said or _bare(words) in said):
        return value, words
    return None, ""


def _their_words(ctx: Any, value: Any, label: str, said: str) -> str:
    """Which of the user's words a value they did not type stands for ("bombay" for Mumbai), as the judge reads them;
    "" when it stands for nothing they wrote."""
    from app.ai import judge

    verdict = judge.ask(ctx, (
        f'The user wrote: "{getattr(ctx, "said", "")}". The assistant filters {label} = "{value}". Which of the '
        'user\'s words does that stand for? Answer {"user_wrote": "<their exact words>"} or {"user_wrote": null} when '
        "they did not ask for it."
    ))  # fmt: skip
    words = str((verdict or {}).get("user_wrote") or "")
    return words if words and _bare(words) in said else ""


def match_values(spec: JsonDict, fields: list[JsonDict], ctx: Any = None) -> str | None:
    """Fixes the case of = and != values of the table's own text columns to the real values (in place). An error when a
    value is not among a column's values and Metabase lists all of them; None when fine or unknown.
    BUG-110 (live): "only for São Paulo" (not in that data) was told "use the one the user means" and became Mumbai.
    A value that is not there is said to be missing; once one was missing this turn, a value the user never said
    cannot stand in for it, unless the AI names it as the same thing as a word the user typed (user_wrote: the
    AI knows "Bangalore" is "Bengaluru"; no list of names in code), and then the answer must say both (BUG-127)."""
    missing: set[str] = getattr(ctx, "missing_values", set()) if ctx is not None else set()
    said = _bare(f"{getattr(ctx, 'said', '')} {getattr(ctx, 'earlier', '')}") if ctx is not None else ""
    by_name = {str(f.get("name", "")).lower(): f for f in fields}
    for flt in spec.get("filters") or []:
        f = by_name.get(str(flt.get("column", "")).lower())
        if not f or flt.get("op") not in ("=", "!=") or mbql.kind_of(f) != "text" or not f.get("id"):
            continue
        wrote = _bare(flt.get("user_wrote") or "")
        if wrote and said and wrote not in said:
            return (f"user_wrote must be the user's own words; they did not write \"{flt.get('user_wrote')}\". "
                    "Leave it out unless the value stands for something they typed.")  # fmt: skip
        got = m.field_values(f["id"])
        if not got:
            continue
        real, more = got
        lower = {_bare(v): v for v in real}
        label = str(f.get("display_name") or f["name"]).replace("_", " ").lower()
        fixed: list[Any] = []
        for v in flt.get("values") or []:
            s = str(v)
            hit = s if s in real else lower.get(_bare(s))
            mine = str(flt.get("user_wrote") or "")
            if hit is None and not more:  # not in the data: the judge says if one of its values is what they meant
                hit, mine = _picked(ctx, s, real, label, said)
            if hit is not None and said and not mine and _bare(hit) not in said:
                # live re-test: "sales in bombay" answered for Mumbai without saying so. A value the user never
                # typed is used only as a reading of their words (judged), and the answer then shows both
                mine = _their_words(ctx, hit, label, said)
                if not mine and not missing:
                    return (f'The user did not write "{hit}". If it is the data\'s name for something they did write, '
                            "call again with user_wrote set to their words; if they did not ask for it, leave the "
                            "filter out.")  # fmt: skip
            if missing and said and _bare(hit or s) not in said and not mine:
                return (f'The user asked for {", ".join(sorted(missing))}, which is not in this data. Never use '
                        f'"{s}" instead unless it is the same thing under another name (then pass user_wrote); '
                        "otherwise tell the user it is not there.")  # fmt: skip
            if hit is not None:
                fixed.append(hit)
                if mine and _bare(hit) != _bare(mine) and ctx is not None:
                    ctx.renamed[hit] = mine
            elif more:
                fixed.append(v)  # not all values are listed: it may still be there
            else:
                if ctx is not None:
                    ctx.missing_values = missing | {f'"{s}"'}
                shown = ", ".join(real[:30]) + (" ..." if len(real) > 30 else "")
                return f'"{s}" is not a {label} in this data (it has {shown}). {USER_WROTE}'
        flt["values"] = fixed
    return None
