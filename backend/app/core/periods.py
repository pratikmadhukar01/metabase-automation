"""Time periods, read the same way everywhere: a dashboard filter's default, a new filter's default, a chart's own
date filter, and the user's words.

QA found "only show 2017" saved as "this year" (BUG-20) and "the last 12 months" saved as "last year" (BUG-38):
the model picked the nearest preset. Here a period is read from what was asked, written in the form each place
takes, and compared with what the user said, so a different period is refused instead of saved.

A period is {"kind": "relative", "n": <whole number or "current">, "unit": day|week|month|quarter|year}
or {"kind": "range", "start": "YYYY-MM-DD", "end": "YYYY-MM-DD"}.
"""

import calendar
import re
from collections.abc import Callable
from datetime import date
from typing import Any

UNITS = ("day", "week", "month", "quarter", "year")
MONTHS = (
    {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
    | {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
    | {"sept": 9}
)
_UNIT = r"(day|week|month|quarter|year)s?"
_YEAR = r"(19[5-9]\d|20\d\d)"
_MONTH = r"(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\.?"
_DAY = r"(\d{4}-\d{2}-\d{2})"
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                 "ten": 10, "eleven": 11, "twelve": 12, "eighteen": 18, "twenty": 20, "thirty": 30}  # fmt: skip
# "2000 rows", "1990 customers": a count, not a year
_COUNTED = (
    r"rows?|records?|items?|characters?|chars?|words?|orders?|customers?|products?|sellers?|users?|units?|"
    r"pieces?|rs|inr|rupees?|lakhs?|crores?|k\b|times|people|employees"
)
_N = r"(\d+|" + "|".join(_NUMBER_WORDS) + r")"

# the user's words, most specific first; each pattern's groups are read by _from_match
_PATTERNS: list[tuple[str, str]] = [
    # open-ended ("since 2017", "before March 2018"): not one period, so nothing is checked against them
    (
        "open",
        rf"\b(?:since|after|before|until|till|up\s+to|onwards?\s+from|from)\s+(?:the\s+)?(?:{_MONTH}[\s,\-]*)?"
        rf"(?:q[1-4][\s\-/]*)?{_YEAR}\b(?!\s*(?:to|till|until|and|-)\s*\d)",
    ),
    ("days", rf"\b(?:between|from)\s+{_DAY}\s+(?:and|to|till|until|-)\s+{_DAY}\b"),
    ("days", rf"\b{_DAY}\s*(?:~|to|till|until)\s*{_DAY}\b"),
    ("quarter", rf"\bq([1-4])[\s\-/]*{_YEAR}\b"),
    ("quarter_r", rf"\b{_YEAR}[\s\-/]*q([1-4])\b"),
    # one named day: "1st jan 2026", "1 January, 2026", "jan 1st 2026" (BUG-121: read as the whole of January)
    ("dmy", rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}[\s,\-]*{_YEAR}\b"),
    ("mdy", rf"\b{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?[\s,]+{_YEAR}\b"),
    ("month", rf"\b{_MONTH}[\s,\-]*{_YEAR}\b"),
    ("month_num", rf"\b{_YEAR}-(0[1-9]|1[0-2])\b(?!-\d)"),
    ("day", rf"\b{_DAY}\b"),
    ("past", rf"\b(?:last|past|previous|pichhle|pichle)\s+{_N}\s+{_UNIT}\b"),
    ("this", rf"\b(?:this|current)\s+{_UNIT}\b"),
    ("last1", rf"\b(?:last|previous|pichhle|pichle)\s+{_UNIT}\b"),
    ("today", r"\b(today|aaj)\b"),
    ("yesterday", r"\byesterday\b"),
    ("year", rf"(?<![\d,.₹$])\b{_YEAR}\b(?![\d,.%])(?!\s*(?:{_COUNTED})\b)"),
]


def _unit(word: str) -> str:
    word = word.lower()
    return word[:-1] if word.endswith("s") else word


def _num(word: str) -> int:
    return int(word) if word.isdigit() else _NUMBER_WORDS[word.lower()]


def _month_range(y: int, m: int) -> dict[str, Any]:
    last = calendar.monthrange(y, m)[1]
    return {"kind": "range", "start": f"{y:04d}-{m:02d}-01", "end": f"{y:04d}-{m:02d}-{last:02d}"}


def _quarter_range(y: int, q: int) -> dict[str, Any]:
    first, last = 3 * q - 2, 3 * q
    return {"kind": "range", "start": f"{y:04d}-{first:02d}-01", "end": _month_range(y, last)["end"]}


def _valid_day(text: str) -> bool:
    try:
        date.fromisoformat(text)
        return True
    except ValueError:
        return False


def _from_match(kind: str, g: tuple[Any, ...]) -> dict[str, Any] | None:
    if kind == "open":
        return {"kind": "open"}
    if kind == "days":
        a, b = sorted(g[:2])
        return {"kind": "range", "start": a, "end": b} if _valid_day(a) and _valid_day(b) else None
    if kind == "quarter":
        return _quarter_range(int(g[1]), int(g[0]))
    if kind == "quarter_r":
        return _quarter_range(int(g[0]), int(g[1]))
    if kind in ("dmy", "mdy"):
        d, mon, y = (g[0], g[1], g[2]) if kind == "dmy" else (g[1], g[0], g[2])
        day = f"{int(y):04d}-{MONTHS[mon.lower()]:02d}-{int(d):02d}"
        return {"kind": "range", "start": day, "end": day} if _valid_day(day) else None
    if kind == "month":
        return _month_range(int(g[1]), MONTHS[g[0].lower()])
    if kind == "month_num":
        return _month_range(int(g[0]), int(g[1]))
    if kind == "day":
        return {"kind": "range", "start": g[0], "end": g[0]} if _valid_day(g[0]) else None
    if kind == "past":
        n = _num(g[0])
        return {"kind": "relative", "n": n, "unit": _unit(g[1])} if n >= 1 else None
    if kind == "this":
        return {"kind": "relative", "n": "current", "unit": _unit(g[0])}
    if kind == "last1":
        return {"kind": "relative", "n": 1, "unit": _unit(g[0])}
    if kind == "today":
        return {"kind": "relative", "n": "current", "unit": "day"}
    if kind == "yesterday":
        return {"kind": "relative", "n": 1, "unit": "day"}
    if kind == "year":
        return {"kind": "range", "start": f"{g[0]}-01-01", "end": f"{g[0]}-12-31"}
    return None


# Metabase's stored forms of a date filter value
_TOKEN = re.compile(r"^(this|last)(day|week|month|quarter|year)$")
_PAST = re.compile(r"^(?:past|last)(\d+)(day|week|month|quarter|year)s?~?$")
_RANGE = re.compile(rf"^{_DAY}~{_DAY}$")
_QY = re.compile(r"^q([1-4])-(\d{4})$")
_YM = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def _from_stored(text: str) -> dict[str, Any] | None:
    key = text.lower().replace(" ", "").replace("_", "")
    if key in ("today", "thisday"):
        return {"kind": "relative", "n": "current", "unit": "day"}
    if key in ("yesterday", "lastday"):
        return {"kind": "relative", "n": 1, "unit": "day"}
    if m := _TOKEN.match(key):
        return {"kind": "relative", "n": "current" if m.group(1) == "this" else 1, "unit": m.group(2)}
    if m := _PAST.match(key):
        return {"kind": "relative", "n": int(m.group(1)), "unit": m.group(2)} if int(m.group(1)) >= 1 else None
    if m := _RANGE.match(key):
        return _from_match("days", m.groups())
    if m := _QY.match(key):
        return _quarter_range(int(m.group(2)), int(m.group(1)))
    if m := _YM.match(key):
        return _month_range(int(m.group(1)), int(m.group(2)))
    return None


def read(value: Any) -> dict[str, Any] | None:
    """One period from a value: a stored form ("past12months", "2017-01-01~2017-12-31", "Q3-2017") or words
    ("last 12 months", "2017", "March 2018", "Q3 2017", "this year"). None when it is not one clear period."""
    text = str(value or "").strip()
    if not text:
        return None
    stored = _from_stored(text)
    if stored is not None:
        return stored
    found = find(text)
    return found


def find(words: str) -> dict[str, Any] | None:
    """The one period the user's words name, or None when they name none or several ("this month vs last month":
    a comparison, not one period)."""
    text, found = str(words or "").lower(), []
    for kind, pattern in _PATTERNS:
        for m in re.finditer(pattern, text):
            p = _from_match(kind, m.groups())
            if p is not None:
                found.append(p)
        text = re.sub(pattern, " ", text)  # a matched phrase is not read again by a later, looser pattern
    if any(p["kind"] == "open" for p in found):
        return None
    distinct: list[dict[str, Any]] = []
    for p in found:
        if not any(same(p, q) for q in distinct):
            distinct.append(p)
    return distinct[0] if len(distinct) == 1 else None


def same(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    if a is None or b is None or a["kind"] != b["kind"]:
        return False
    if a["kind"] == "range":
        return (a["start"], a["end"]) == (b["start"], b["end"])
    return (a["n"], a["unit"]) == (b["n"], b["unit"])


def words(p: dict[str, Any]) -> str:
    """How the period reads to a person, and a form read() takes back."""
    if p["kind"] == "relative":
        if p["n"] == "current":
            return "today" if p["unit"] == "day" else f"this {p['unit']}"
        return f"the last {p['unit']}" if p["n"] == 1 else f"the last {p['n']} {p['unit']}s"
    start, end = date.fromisoformat(p["start"]), date.fromisoformat(p["end"])
    if start == end:
        return p["start"]
    if (start.month, start.day, end.month, end.day) == (1, 1, 12, 31) and start.year == end.year:
        return str(start.year)
    if (
        start.day == 1
        and start.year == end.year
        and end == date.fromisoformat(_month_range(end.year, end.month)["end"])
    ):
        if start.month == end.month:
            return f"{calendar.month_name[start.month]} {start.year}"
        if start.month % 3 == 1 and end.month == start.month + 2:
            return f"Q{(start.month + 2) // 3} {start.year}"
    return f"{p['start']} to {p['end']}"


def to_param(p: dict[str, Any], param_type: str) -> tuple[str | None, str | None]:
    """The value a dashboard date filter of this type stores, or an error naming what the filter can take."""
    kind = str(param_type or "date/all-options").split("/")[-1]
    rel = p["kind"] == "relative"
    if rel:
        if p["n"] == "current":
            value = f"this{p['unit']}"
        elif p["n"] == 1 and p["unit"] in ("week", "month", "year"):
            value = f"last{p['unit']}"
        else:
            value = f"past{p['n']}{p['unit']}s"
    else:
        value = p["start"] if p["start"] == p["end"] else f"{p['start']}~{p['end']}"
    shown = words(p)
    if kind in ("all-options", "") or (kind == "relative" and rel) or (kind == "range" and not rel):
        return value, None
    if kind == "single" and not rel and p["start"] == p["end"]:
        return value, None
    if kind == "month-year" and not rel:
        s, e = date.fromisoformat(p["start"]), date.fromisoformat(p["end"])
        if s.day == 1 and (s.year, s.month) == (e.year, e.month) and words(p).split()[0] in calendar.month_name:
            return f"{s.year:04d}-{s.month:02d}", None
    if kind == "quarter-year" and not rel and words(p).startswith("Q"):
        s = date.fromisoformat(p["start"])
        return f"Q{(s.month + 2) // 3}-{s.year}", None
    takes = {"relative": "a relative period (this month, the last 30 days)", "single": "one date",
             "range": "a date range", "month-year": "one month", "quarter-year": "one quarter"}.get(kind, kind)  # fmt: skip
    return None, f"This filter takes {takes}, not {shown}. Ask the user, or change the filter's type first."


def to_filter(p: dict[str, Any]) -> dict[str, Any]:
    """A chart's own date filter (app/integrations/mbql.py's shape) for the period."""
    if p["kind"] == "relative":
        if p["n"] == "current":
            return {"op": "this", "unit": p["unit"], "values": []}
        return {"op": "last", "unit": p["unit"], "values": [p["n"]]}
    return {"op": "between", "values": [p["start"], p["end"]]}


def of_filter(flt: dict[str, Any]) -> dict[str, Any] | None:
    """The period a chart's date filter means (None for any other filter)."""
    op, vals = flt.get("op"), flt.get("values") or []
    if op == "this":
        return {"kind": "relative", "n": "current", "unit": flt.get("unit")}
    if op == "last" and vals:
        return {"kind": "relative", "n": int(vals[0]), "unit": flt.get("unit")}
    if op == "between" and len(vals) == 2 and all(_valid_day(str(v)[:10]) for v in vals):
        a, b = sorted(str(v)[:10] for v in vals)
        return {"kind": "range", "start": a, "end": b}
    if op == "=" and len(vals) == 1 and _valid_day(str(vals[0])[:10]):
        return {"kind": "range", "start": str(vals[0])[:10], "end": str(vals[0])[:10]}
    return None


def mismatch(said: str, chosen: dict[str, Any] | None, write: Callable[[dict[str, Any]], str]) -> str | None:
    """An error when the user named one clear period and the change uses another. `write`: how to write the asked
    period in this tool's arguments."""
    asked = find(said)
    if asked is None or same(asked, chosen):
        return None
    got = words(chosen) if chosen else "no date period"
    return (
        f"The user asked for {words(asked)}, but this uses {got}. Use exactly {words(asked)}: {write(asked)}. "
        "Never swap a named year, month or number of days for the nearest preset."
    )
