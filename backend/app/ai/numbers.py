"""A chart's result in a director's words: totals, top and bottom, shares and changes, worked out here (never by the
model) and written the Indian way: ₹4.2L, ₹1.3Cr, 1.2L orders, 32%. Any schema: columns are read from what Metabase
says about them (breakout or aggregation, type, unit), with their names only as a fallback."""

import re
from datetime import date, datetime
from typing import Any

from app.core.types import JsonDict

TOP = 5  # items named first
BOTTOM = 3  # and last, when there are many
PERIODS = 6  # latest periods of a time series

_MONEY_TYPES = {"type/Currency", "type/Price", "type/Cost", "type/Income", "type/GrossMargin", "type/Discount"}
_MONEY = re.compile(r"amount|revenue|sales|price|value|payment|freight|cost|profit|income|spend|gmv|turnover|"
                    r"\binr\b|rupee|₹", re.I)  # fmt: skip
_NOT_MONEY = re.compile(r"\b(count|number|qty|quantity|score|rating|days?|hours?|percent|share|rate|ratio)\b|_count\b",
                        re.I)  # fmt: skip
_AVERAGE = re.compile(r"^(avg|average|mean|median)\b|\b(avg|average|mean|median)\b", re.I)
_NUMBER_TYPES = ("type/Integer", "type/BigInteger", "type/Float", "type/Decimal", "type/Number")
_DATE_TYPES = ("type/Date", "type/DateTime", "type/DateTimeWithTZ", "type/DateTimeWithLocalTZ", "type/Instant")
_KEYS = ("type/PK", "type/FK")
_WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"]  # fmt: skip


# ---------------------------------------------------------------- numbers
def indian(n: float) -> str:
    """12,34,567: the Indian grouping of a whole number."""
    s = str(int(round(abs(n))))
    head, tail = s[:-3], s[-3:]
    while len(head) > 2:
        tail = head[-2:] + "," + tail
        head = head[:-2]
    return ("-" if n < 0 else "") + (head + "," + tail if head else tail)


def short(value: Any, money: bool = False) -> str:
    """₹4.2L, ₹1.3Cr, 1.2L, ₹85,400, 4.3: one decimal from a lakh up; a full number below; a small fraction kept."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    a, sign = abs(v), "-" if v < 0 else ""
    if a >= 1e7:
        body = f"{a / 1e7:.1f}".removesuffix(".0") + "Cr"
    elif a >= 1e5:
        body = f"{a / 1e5:.1f}".removesuffix(".0") + "L"
    elif a < 100 and not float(a).is_integer():
        body = f"{a:.1f}".removesuffix(".0")
    else:
        body = indian(a)
    return f"{sign}{'₹' if money else ''}{body}"


def share(part: float, total: float) -> str:
    """32%; "<1%" for a small part, never "0%"."""
    if not total:
        return ""
    p = 100 * part / total
    return "<1%" if 0 < p < 0.5 else f"{round(p)}%"


def change(new: float, old: float) -> str:
    """+12% / -18% from old to new ("" when old is 0)."""
    if not old:
        return ""
    p = round(100 * (new - old) / abs(old))
    return f"{'+' if p > 0 else ''}{p}%"


# ---------------------------------------------------------------- columns
def is_number(col: JsonDict) -> bool:
    t = str(col.get("effective_type") or col.get("base_type") or "")
    return t in _NUMBER_TYPES and col.get("semantic_type") not in _KEYS


def is_date(col: JsonDict) -> bool:
    return str(col.get("effective_type") or col.get("base_type") or "") in _DATE_TYPES or bool(col.get("unit"))


def is_money(col: JsonDict) -> bool:
    words = f"{col.get('display_name') or ''} {col.get('name') or ''}"
    if col.get("semantic_type") in _MONEY_TYPES:
        return True
    return bool(_MONEY.search(words)) and not _NOT_MONEY.search(words)


def is_average(col: JsonDict) -> bool:
    return bool(_AVERAGE.search(f"{col.get('display_name') or ''} {col.get('name') or ''}"))


def label(col: JsonDict) -> str:
    """What a column is called on the chart ("Sum of Amount", "Orders Count")."""
    name = str(col.get("display_name") or col.get("name") or "")
    return name if col.get("display_name") else name.replace("_", " ").strip().capitalize()


def _when(value: Any, unit: str | None) -> str:
    """A period as a person says it: "Oct 2018", "Q4 2018", "2018", "5 Oct 2018", "Monday", "14:00"."""
    unit = unit or ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        n = int(value)
        if unit == "day-of-week" and 1 <= n <= 7:
            return _WEEKDAYS[n - 1]
        if unit == "month-of-year" and 1 <= n <= 12:
            return _MONTHS[n - 1]
        if unit == "hour-of-day":
            return f"{n:02d}:00"
        if unit == "quarter-of-year":
            return f"Q{n}"
        return str(n)
    s = str(value)
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s
    if unit == "year":
        return str(d.year)
    if unit == "quarter":
        return f"Q{(d.month - 1) // 3 + 1} {d.year}"
    if unit == "month":
        return d.strftime("%b %Y")
    if unit == "week":
        return f"week of {d.day} {d.strftime('%b %Y')}"
    if unit in ("hour", "minute"):
        return f"{d.day} {d.strftime('%b %Y %H:%M')}"
    return f"{d.day} {d.strftime('%b %Y')}"


def in_progress(value: Any, unit: str | None, today: date | None = None) -> bool:
    """The period holds today: its figure is not final ("Dec 2026" on 21 Dec 2026)."""
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        return False
    t = today or date.today()
    unit = unit or "day"
    if unit == "year":
        return d.year == t.year
    if unit == "quarter":
        return d.year == t.year and (d.month - 1) // 3 == (t.month - 1) // 3
    if unit == "month":
        return (d.year, d.month) == (t.year, t.month)
    if unit == "week":
        return 0 <= (t - d).days < 7
    return d == t


def _shown(col: JsonDict, value: Any) -> str:
    if value is None:
        return "(empty)"
    if is_date(col):
        return _when(value, col.get("unit"))
    if is_number(col):
        return short(value, is_money(col))
    return str(value)


# ---------------------------------------------------------------- a whole result
def summarize(cols: list[JsonDict], rows: list[list[Any]], said: str = "") -> JsonDict:
    """The figures a director asks about, every one already written as it should be said."""
    if not rows:
        return {"kind": "empty", "rows": 0}
    breakouts = [i for i, c in enumerate(cols) if c.get("source") == "breakout"]
    metrics = [i for i, c in enumerate(cols) if c.get("source") == "aggregation"]
    if not metrics:  # a SQL chart: numbers are measures, the rest are what they are split by
        metrics = [i for i, c in enumerate(cols) if is_number(c) and i not in breakouts]
    dims = breakouts or [i for i in range(len(cols)) if i not in metrics]
    if not metrics:
        return {"kind": "table", "rows": len(rows), "columns": [label(c) for c in cols],
                "first_rows": [[_shown(cols[i], r[i]) for i in range(len(cols))] for r in rows[:10]]}  # fmt: skip
    m = metrics[0]
    out: JsonDict = {"measure": label(cols[m]), "rows": len(rows)}
    if len(metrics) > 1:
        out["other_measures"] = [label(cols[i]) for i in metrics[1:]]

    def extra(r: list[Any]) -> JsonDict:
        return {label(cols[i]): _shown(cols[i], r[i]) for i in metrics[1:]}

    if not dims:
        out["kind"] = "number"
        out["value"] = _shown(cols[m], rows[0][m])
        out.update(extra(rows[0]))
        return out
    nums = [(r, float(r[m])) for r in rows if isinstance(r[m], (int, float)) and not isinstance(r[m], bool)]
    additive = not is_average(cols[m])
    total = sum(v for _, v in nums)
    if additive and len(nums) > 1:
        out["total"] = short(total, is_money(cols[m]))
    if (
        len(dims) == 1
        and is_date(cols[dims[0]])
        and cols[dims[0]].get("unit") not in ("day-of-week", "month-of-year", "hour-of-day", "quarter-of-year")
    ):
        d = dims[0]
        series = sorted(nums, key=lambda x: str(x[0][d]))
        out["kind"] = "over time"
        out["by"] = label(cols[d])
        out["from"], out["to"] = _when(series[0][0][d], cols[d].get("unit")), _when(
            series[-1][0][d], cols[d].get("unit")
        )
        out["latest"] = {"period": out["to"], "value": _shown(cols[m], series[-1][1]), **extra(series[-1][0])}
        if len(series) > 1:
            prev = series[-2]
            out["previous"] = {"period": _when(prev[0][d], cols[d].get("unit")), "value": _shown(cols[m], prev[1])}
            out["change_from_previous"] = change(series[-1][1], prev[1])
            out["change_first_to_latest"] = change(series[-1][1], series[0][1])
        hi, lo = max(series, key=lambda x: x[1]), min(series, key=lambda x: x[1])
        out["highest"] = {"period": _when(hi[0][d], cols[d].get("unit")), "value": _shown(cols[m], hi[1])}
        out["lowest"] = {"period": _when(lo[0][d], cols[d].get("unit")), "value": _shown(cols[m], lo[1])}
        out["last_periods"] = [{"period": _when(r[d], cols[d].get("unit")), "value": _shown(cols[m], v)}
                               for r, v in series[-PERIODS:]]  # fmt: skip
        if in_progress(series[-1][0][d], cols[d].get("unit")):  # live: "last month vs the month before" on 21 Dec
            # compared December (not over) with November: the last finished period is the one before it
            out["latest_not_over"] = f"{out['to']} is not over yet: its figure is so far"
            if len(series) > 1:
                out["last_finished"] = out["previous"]
            if len(series) > 2:
                before = series[-3]
                out["before_last_finished"] = {"period": _when(before[0][d], cols[d].get("unit")),
                                               "value": _shown(cols[m], before[1])}  # fmt: skip
                out["change_last_finished"] = change(series[-2][1], before[1])
        return out
    ranked = sorted(nums, key=lambda x: -x[1])

    def item(r: list[Any], v: float) -> JsonDict:
        name = " / ".join(_shown(cols[i], r[i]) for i in dims)
        one = {"name": name, "value": _shown(cols[m], v)}
        if additive and total and len(nums) > 1:
            one["share"] = share(v, total)
        return one | extra(r)

    out["kind"] = "ranking"
    out["by"] = " and ".join(label(cols[i]) for i in dims)
    out["groups"] = len(ranked)
    out["top"] = [item(r, v) for r, v in ranked[:TOP]]
    if len(ranked) > TOP + BOTTOM:
        out["bottom"] = [item(r, v) for r, v in ranked[-BOTTOM:]]
    elif len(ranked) > TOP:
        out["top"] = [item(r, v) for r, v in ranked]
    listed = {i["name"] for i in out["top"] + out.get("bottom", [])}
    named = [(n, r, v) for n, (r, v) in enumerate(ranked) if _named_in(item(r, v)["name"], said)]
    if named and any(item(r, v)["name"] not in listed for _, r, v in named):  # BUG-124: "mumbai or delhi?"
        out["asked_about"] = [dict(item(r, v), rank=n + 1) for n, r, v in named]
    return out


def groups_named(summary: JsonDict, said: str) -> set[str]:
    """The groups of a ranking that the user's message names."""
    items = summary.get("top", []) + summary.get("bottom", []) + summary.get("asked_about", [])
    return {i["name"] for i in items if _named_in(i["name"], said)}


def _named_in(name: str, said: str) -> bool:
    """The user's message names this group ("pune" for "Pune"; never a lone number or letter)."""
    name = name.strip()
    if len(name) < 3 or not said:
        return False
    return bool(re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", said, re.I))


def figures(summary: Any) -> set[str]:
    """Every figure a reply may quote from a summary (its values, shares, changes and period labels)."""
    found: set[str] = set()
    if isinstance(summary, dict):
        for k, v in summary.items():
            if k not in ("kind", "measure", "by", "other_measures"):
                found |= figures(v)
    elif isinstance(summary, list):
        for v in summary:
            found |= figures(v)
    elif summary is not None and not isinstance(summary, bool):
        found.add(str(summary))
    return found


# ---------------------------------------------------------------- checking a reply
_FIGURE = re.compile(
    r"(?<![\w.])(?:₹|rs\.?\s?|inr\s?)?\d[\d,]*(?:\.\d+)?\s?(?:%|percent\b|cr\b|crores?\b|l\b|lakhs?\b|lacs?\b|k\b)?",
    re.I,
)


def norm(token: str) -> str:
    """₹4.2 lakh, Rs 4.2L, 4.2 L -> ₹4.2L; 32 percent -> 32%; 1,20,000 -> 120000."""
    t = token.strip().lower().replace(" ", "")
    money = t.startswith(("₹", "rs", "inr"))
    t = re.sub(r"^(₹|rs\.?|inr)", "", t)
    t = re.sub(r"(crores?|cr)$", "cr", t)
    t = re.sub(r"(lakhs?|lacs?|l)$", "l", t)
    t = re.sub(r"percent$", "%", t)
    t = t.replace(",", "")
    if re.fullmatch(r"\d+\.0+(cr|l)?", t):
        t = re.sub(r"\.0+", "", t)
    return ("₹" if money else "") + t


def quotes_any(text: str, allowed: set[str]) -> bool:
    """The reply names at least one of the figures read."""
    ok = {norm(a).lstrip("₹+-") for a in allowed}
    return any(norm(t).lstrip("₹+-") in ok for t in _FIGURE.findall(text or ""))


def is_amount(token: str) -> bool:
    """A figure that can only come from data: money, a share, lakhs or crores ("₹0", "32%", "1.2L")."""
    n = norm(token)
    return n.startswith("₹") or bool(re.search(r"(%|percent|cr|crores?|l|lakhs?|lacs?)$", n))


def unread_amounts(text: str, said: str = "", before: str = "") -> list[str]:
    """With nothing read this turn: the money, shares, lakhs and crores in a reply that are not in the user's message
    or the conversation before (a follow-up may repeat an earlier answer)."""
    known = {norm(t).lstrip("₹") for t in _FIGURE.findall(f"{said} {before}")}
    return [raw.strip() for raw in _FIGURE.findall(text or "") if is_amount(raw) and norm(raw).lstrip("₹") not in known]


def unread_figures(text: str, allowed: set[str], said: str = "", names: str = "") -> list[str]:
    """Figures in a reply that are not in the data read this turn (nor in the user's message, a chart's name, a
    year, or a small count like "top 3"). A figure is allowed with or without its ₹."""
    ok = {norm(a) for a in allowed} | {norm(t) for t in _FIGURE.findall(f"{said} {names}")}
    ok |= {o.lstrip("₹") for o in ok}
    ok |= {o.lstrip("+-").lstrip("₹") for o in ok}  # "down 40%" for -40%
    bad = []
    for raw in _FIGURE.findall(text or ""):
        n = norm(raw)
        bare = n.lstrip("₹").lstrip("+-")
        if not bare or n in ok or bare in ok:
            continue
        if re.fullmatch(r"\d{1,2}", bare) and int(bare) <= 12 and not n.startswith("₹"):
            continue  # "top 3", "5 cities", "12 months"; never "₹0" (live: said with nothing read)
        if re.fullmatch(r"(19|20)\d\d", bare):
            continue  # a year
        bad.append(raw.strip())
    return bad
