"""Query-builder charts, in plain terms.

Metabase saves a query-builder chart as "MBQL" (its own query format, with ids and uuids). Gemini never edits MBQL.
Instead both sides use a SIMPLE description of the query:

    {
      "metric": "sum",                       count | sum | avg | min | max | distinct | rows (no summary, just rows)
      "column": "amount",                    the column the metric uses (not needed for count / rows)
      "group_by": [{"column": "created_at", "unit": "month"}],   0-2 columns; unit only for date columns
      "filters": [{"column": "city", "op": "=", "values": ["Mumbai", "Pune"]}],
      "sort": {"by": "metric", "direction": "desc"},             by "metric" or a group-by column; or null
      "limit": 5,                             or null
      "joins": [{"table": "customers", "left": "customer_id", "right": "id"}]     optional, up to 3
      "more": [{"metric": "sum", "column": "amount", "as": "line"}]   optional: up to 2 more measures in the same
                                              chart (sort "metric" = the first); "as" (bar/line/area) draws a combo
      "then_sort": "asc"                      optional, with sort by metric + limit: the top N picked, then shown
    }                                         in this order (a top 10 shown smallest first; a second query stage)

A measure may use a calculation instead of one column: "formula": "quantity * unit_price" (number columns and
numbers with + - * / and brackets), with sum, avg, min or max; "label" names it ("Revenue"). Metabase stores it as a
custom expression inside the summary, which its editor shows and edits.

measures(spec) lists every measure, the first one included.

A join adds another table (left join, as Metabase's editor does): its columns are then named "<alias>.<column>"
("customers.name"; the alias is the table's own name unless given), usable anywhere a column is. "left" is a column
of the chart's table or of an earlier join, "right" a column of the joined table; both must be the same kind.

read() turns a chart's MBQL into this description (None if the chart uses things it cannot express, such as custom
columns), check() finds mistakes in a description, build() makes MBQL from it, and describe() says it in words.
No requests here: the caller passes the table's columns (from Metabase's metadata) and, for joins, a lookup that
finds another table by name or id ({"table_id", "name", "fields"}, or None).
"""

import re
import uuid
from collections.abc import Callable
from typing import Any

from app.core import periods
from app.core.types import JsonDict

METRICS = ("count", "sum", "avg", "min", "max", "distinct", "rows")
NUMERIC_ONLY = ("sum", "avg")
DATE_UNITS = ("day", "week", "month", "quarter", "year")
# group by only (Metabase breakout units): a part of the date, so all Mondays together. Live: "which weekday gets the
# most orders?" was refused and became orders per DAY.
PART_UNITS = ("hour-of-day", "day-of-week", "day-of-month", "week-of-year", "month-of-year", "quarter-of-year")
GROUP_UNITS = ("hour",) + DATE_UNITS + PART_UNITS
UNIT_WORDS = {"hour-of-day": "hour of the day", "day-of-week": "weekday", "day-of-month": "day of the month",
              "week-of-year": "week of the year", "month-of-year": "month of the year",
              "quarter-of-year": "quarter of the year"}  # fmt: skip
_PART_ALIASES = {"weekday": "day-of-week", "weekdays": "day-of-week", "day of week": "day-of-week",
                 "dow": "day-of-week", "day name": "day-of-week", "hour of day": "hour-of-day",
                 "time of day": "hour-of-day", "day of month": "day-of-month", "week of year": "week-of-year",
                 "month of year": "month-of-year", "month name": "month-of-year",
                 "quarter of year": "quarter-of-year", "hourly": "hour", "hours": "hour"}  # fmt: skip
OPS = ("=", "!=", ">", ">=", "<", "<=", "between", "contains", "is-empty", "not-empty", "last", "this")
# words Gemini (or a person) often uses for the same thing: accepted, so a near miss costs no extra round trip
OP_ALIASES = {"==": "=", "equals": "=", "is": "=", "<>": "!=", "not": "!=", "past": "last", "previous": "last",
              "in the last": "last", "current": "this", "in": "=", "is any of": "=", "is one of": "=", "any of": "=",
              "one of": "=", "not in": "!=", "is not one of": "!="}  # fmt: skip  # BUG-124: "in" [Mumbai, Delhi]
METRIC_WORDS = ("metric", "value", "total", "result")  # "sort by the total" = by the metric


def _unit(raw: Any, default: str, allowed: tuple[str, ...] = DATE_UNITS) -> str:
    """'days' -> 'day', 'Months' -> 'month', 'weekday' -> 'day-of-week' (grouping only). Unknown units are refused
    with the list."""
    unit = str(raw or default).strip().lower().replace("_", "-")
    if allowed is GROUP_UNITS:
        unit = _PART_ALIASES.get(unit.replace("-", " "), unit)
        if unit in allowed:
            return unit
    unit = {"daily": "day", "weekly": "week", "monthly": "month", "quarterly": "quarter", "yearly": "year"}.get(
        unit, unit
    )
    if unit not in DATE_UNITS and unit.endswith("s") and unit[:-1] in DATE_UNITS:
        unit = unit[:-1]
    if unit not in DATE_UNITS:
        raise QueryError(f"Unknown date unit '{raw}'. Use one of: {', '.join(allowed)}.")
    return unit


MAX_GROUPS = 2
MAX_MORE = 2  # measures after the first: "orders and revenue per month" is 2
SERIES_SHAPES = ("bar", "line", "area")
MAX_LIMIT = 2000
MAX_JOINS = 3
Lookup = Callable[[Any], JsonDict | None]  # another table by name (str) or id (int): {"table_id", "name", "fields"}
_JOIN_KEYS = {"lib/type", "lib/options", "alias", "strategy", "fields", "conditions", "stages", "ident"}
_STAGE_KEYS = {
    "lib/type",
    "source-table",
    "aggregation",
    "breakout",
    "filters",
    "order-by",
    "limit",
    "joins",
    "lib/stage-metadata",
}
_METRIC_WORDS = {"count": "Count of rows", "sum": "Sum of", "avg": "Average of", "min": "Minimum of", "max": "Maximum of",
                 "distinct": "Number of different", "rows": "Rows"}  # fmt: skip
_OP_WORDS = {"=": "is", "!=": "is not", ">": "is more than", ">=": "is at least", "<": "is less than",
             "<=": "is at most", "contains": "contains", "is-empty": "is empty", "not-empty": "is not empty"}  # fmt: skip


class QueryError(ValueError):
    """A description that cannot become a valid query; the message says why, in plain words."""


# ---------------------------------------------------------------- calculations ("quantity * unit_price")
FORMULA_METRICS = ("sum", "avg", "min", "max")
MAX_FORMULA = 200
MAX_FORMULA_COLUMNS = 4
_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|([A-Za-z_][\w.]*|\[[^\[\]]{1,80}\])|([-+*/()×÷]))")  # [col]: Metabase style
_PRECEDENCE = {"+": 1, "-": 1, "*": 2, "/": 2}
Formula = Any  # a number, a column dict, or [op, left, right]


def parse_formula(text: Any, col: Callable[[Any, str], JsonDict]) -> Formula:
    """A checked calculation: [op, left, right] with column dicts (from col) and numbers at the ends."""
    raw = str(text or "").strip()
    if not raw:
        raise QueryError('A formula is empty. Write it like "quantity * unit_price".')
    if len(raw) > MAX_FORMULA:
        raise QueryError(f"A formula can be at most {MAX_FORMULA} characters.")
    tokens: list[tuple[str, str]] = []
    at = 0
    while at < len(raw):
        m = _TOKEN.match(raw, at)
        if not m or m.end() == at:
            if raw[at:].strip() == "":
                break
            raise QueryError(
                f'The formula "{raw}" can only use number columns, numbers, + - * / and brackets '
                f'(not "{raw[at:].strip()[:15]}").'
            )
        at = m.end()
        num, name, op = m.groups()
        if name and name.startswith("["):
            name = name[1:-1].strip()
        tokens.append(("num", num) if num else ("name", name) if name else ("op", {"×": "*", "÷": "/"}.get(op, op)))
    pos = 0
    used: list[str] = []

    def peek() -> tuple[str, str] | None:
        return tokens[pos] if pos < len(tokens) else None

    def atom() -> Formula:
        nonlocal pos
        t = peek()
        if t is None:
            raise QueryError(f'The formula "{raw}" ends too early.')
        pos += 1
        if t == ("op", "("):
            inner = expr(0)
            if peek() != ("op", ")"):
                raise QueryError(f'The formula "{raw}" has a bracket that is not closed.')
            pos += 1
            return inner
        if t == ("op", "-") and peek() and peek()[0] == "num":  # type: ignore[index]
            pos += 1
            return -float(tokens[pos - 1][1]) if "." in tokens[pos - 1][1] else -int(tokens[pos - 1][1])
        if t[0] == "num":
            return float(t[1]) if "." in t[1] else int(t[1])
        if t[0] == "name":
            f = col(t[1], "the formula")
            if kind_of(f) != "number":
                raise QueryError(f"'{f['name']}' is not a number column, so it cannot be used in a formula.")
            used.append(f["name"])
            return f
        raise QueryError(f'The formula "{raw}" has "{t[1]}" where a column or number should be.')

    def expr(least: int) -> Formula:  # precedence climbing: * and / before + and -, left to right
        nonlocal pos
        left = atom()
        while True:
            t = peek()
            if t is None or t[0] != "op" or t[1] not in _PRECEDENCE or _PRECEDENCE[t[1]] < least:
                return left
            pos += 1
            left = [t[1], left, expr(_PRECEDENCE[t[1]] + 1)]

    tree = expr(1)
    if pos != len(tokens):
        raise QueryError(f'The formula "{raw}" has something extra at "{tokens[pos][1]}".')
    if not isinstance(tree, list):
        raise QueryError(
            f'The formula "{raw}" is a single column or number: use "column" for one column, or calculate '
            "with + - * /."
        )
    if len(used) > MAX_FORMULA_COLUMNS:
        raise QueryError(f"A formula can use at most {MAX_FORMULA_COLUMNS} columns.")
    return tree


def formula_text(tree: Formula, parent: int = 0, right: bool = False) -> str:
    """'quantity * unit_price', brackets only where needed."""
    if isinstance(tree, dict):
        return str(tree["name"])
    if not isinstance(tree, list):
        return str(tree)
    op, a, b = tree
    level = _PRECEDENCE[op]
    text = f"{formula_text(a, level)} {op} {formula_text(b, level, True)}"
    return f"({text})" if level < parent or (right and level == parent) else text


def formula_columns(tree: Formula) -> list[str]:
    if isinstance(tree, dict):
        return [str(tree["name"])]
    if isinstance(tree, list):
        return formula_columns(tree[1]) + formula_columns(tree[2])
    return []


# ---------------------------------------------------------------- columns
def kind_of(field: JsonDict) -> str:
    """'date', 'number' or 'text' for one column from Metabase's metadata."""
    t = f"{field.get('base_type', '')} {field.get('effective_type', '')}"
    if any(x in t for x in ("Date", "Time")):
        return "date"
    if any(x in t for x in ("Integer", "Decimal", "Float", "Number", "BigInteger")):
        return "number"
    return "text"


def table_of(card: JsonDict) -> int | None:
    """The table a query-builder chart reads, or None (a SQL chart, or a chart built on another question)."""
    st = _stage(card.get("dataset_query") or {})
    table = st.get("source-table") if st else None
    return table if isinstance(table, int) else None


def _stage(q: JsonDict) -> JsonDict | None:
    """The query's one real stage. A second stage that only re-sorts the rows (then_sort) is allowed."""
    stages = q.get("stages")
    if not isinstance(stages, list) or not stages or stages[0].get("lib/type") != "mbql.stage/mbql":
        return None
    if len(stages) == 1 or (len(stages) == 2 and _resort(stages[1]) is not None):
        return stages[0]
    return None


def _resort(st: Any) -> tuple[str, str] | None:
    """(direction, column) of a stage that only sorts the rows of the stage before it, else None."""
    if not isinstance(st, dict) or set(st) - {"lib/type", "order-by", "lib/stage-metadata"}:
        return None
    order = st.get("order-by") or []
    if len(order) != 1 or not isinstance(order[0], list) or len(order[0]) != 3:
        return None
    direction, ref = order[0][0], order[0][2]
    if direction not in ("asc", "desc") or not (
        isinstance(ref, list) and ref[0] == "field" and isinstance(ref[2], str)
    ):
        return None
    return direction, ref[2]


# ---------------------------------------------------------------- MBQL -> description
def read(dataset_query: JsonDict, fields: list[JsonDict], lookup: Lookup | None = None) -> JsonDict | None:
    """The simple description of a query-builder query, or None when it uses something it cannot express."""
    st = _stage(dataset_query)
    if st is None or set(st) - _STAGE_KEYS:
        return None
    resort = _resort(dataset_query["stages"][1]) if len(dataset_query["stages"]) == 2 else None
    by_id: dict[Any, str] = {(None, f["id"]): f["name"] for f in fields}
    try:
        joins = _read_joins(st.get("joins") or [], by_id, lookup)
        if joins is None:
            return None
        aggs = st.get("aggregation") or []
        if len(aggs) > MAX_MORE + 1:
            return None
        spec: JsonDict = {"metric": "rows", "column": None, "group_by": [], "filters": [], "sort": None, "limit": None}
        agg_uuid = None
        read_aggs = []
        for a in aggs:
            if a[0] not in METRICS or a[0] == "rows" or (a[0] == "count" and len(a) > 2):
                return None
            if a[0] != "count" and isinstance(a[2], list) and a[2][0] in _PRECEDENCE:
                if a[0] not in FORMULA_METRICS:
                    return None
                x: JsonDict = {"metric": a[0], "column": None, "formula": formula_text(_read_formula(a[2], by_id))}
            else:
                x = {"metric": a[0], "column": _column(a[2], by_id) if a[0] != "count" else None}
            if a[1].get("display-name"):
                x["label"] = a[1]["display-name"]
            read_aggs.append(x)
        if read_aggs:
            spec.update({k: v for k, v in read_aggs[0].items()})
            agg_uuid = aggs[0][1].get("lib/uuid")
            if read_aggs[1:]:
                spec["more"] = read_aggs[1:]
        for b in st.get("breakout") or []:
            g = {"column": _column(b, by_id)}
            if b[1].get("temporal-unit"):
                g["unit"] = b[1]["temporal-unit"]
            spec["group_by"].append(g)
        for f in st.get("filters") or []:
            spec["filters"].append(_read_filter(f, by_id))
        for o in st.get("order-by") or []:
            if spec["sort"] is not None:
                return None  # more than one sort: not expressible
            target = o[2]
            if target[0] == "aggregation":
                if target[2] != agg_uuid:
                    return None
                spec["sort"] = {"by": "metric", "direction": o[0]}
            else:
                spec["sort"] = {"by": _column(target, by_id), "direction": o[0]}
        spec["limit"] = st.get("limit")
        if joins:
            spec["joins"] = joins
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    if spec["metric"] == "rows" and spec["group_by"]:
        return None
    if resort is not None:
        first = result_columns(spec)[1][:1]
        if not (spec["sort"] and spec["sort"]["by"] == "metric" and spec["limit"] and first == [resort[1]]):
            return None
        spec["then_sort"] = resort[0]
    return spec


def _read_formula(t: Any, by_id: dict[Any, str]) -> Formula:
    if isinstance(t, (int, float)) and not isinstance(t, bool):
        return t
    if isinstance(t, list) and t and t[0] == "field":
        return {"name": _column(t, by_id)}
    if isinstance(t, list) and len(t) == 4 and t[0] in _PRECEDENCE:
        return [t[0], _read_formula(t[2], by_id), _read_formula(t[3], by_id)]
    raise ValueError("a calculation this description cannot show")


def _read_joins(raw: list[Any], by_id: dict[Any, str], lookup: Lookup | None) -> list[JsonDict] | None:
    """The joins of a query, adding the joined columns to by_id; None when one is not a plain left join on one
    column pair (or the joined table cannot be found)."""
    out = []
    for j in raw:
        if lookup is None or not isinstance(j, dict) or set(j) - _JOIN_KEYS:
            return None
        if j.get("strategy", "left-join") != "left-join" or len(j.get("conditions") or []) != 1:
            return None
        stages = j.get("stages") or []
        if len(stages) != 1 or set(stages[0]) - {"lib/type", "source-table", "lib/stage-metadata"}:
            return None
        t = lookup(stages[0].get("source-table"))
        alias = j.get("alias")
        cond = j["conditions"][0]
        if t is None or not alias or cond[0] != "=" or len(cond) != 4:
            return None
        left = _column(cond[2], by_id)
        right = cond[3]
        if right[1].get("join-alias") != alias:
            return None
        for f in t["fields"]:
            by_id[(alias, f["id"])] = f"{alias}.{f['name']}"
        out.append({"table": t["name"], "table_id": t["table_id"], "alias": alias, "left": left,
                    "right": _column(right, by_id).split(".", 1)[1]})  # fmt: skip
    return out


def _column(ref: Any, by_id: dict[Any, str]) -> str:
    key = (ref[1].get("join-alias"), ref[2]) if isinstance(ref, list) and len(ref) == 3 else None
    if not (ref[0] == "field" and isinstance(ref[2], int) and key in by_id):
        raise ValueError("not a column of this table or its joins")
    return by_id[key]


def _read_filter(f: list[Any], by_id: dict[Any, str]) -> JsonDict:
    op, col = f[0], _column(f[2], by_id)
    args = f[3:]
    if op == "in":
        return {"column": col, "op": "=", "values": list(args)}
    if op == "not-in":
        return {"column": col, "op": "!=", "values": list(args)}
    if op == "time-interval":
        n, unit = args[0], args[1]
        if n == "current":
            return {"column": col, "op": "this", "unit": unit, "values": []}
        if isinstance(n, int) and n < 0:
            return {"column": col, "op": "last", "unit": unit, "values": [-n]}
        raise ValueError("future date ranges are not supported")
    if op in ("is-empty", "not-empty"):
        return {"column": col, "op": op, "values": []}
    if op in OPS:
        return {"column": col, "op": op, "values": list(args)}
    raise ValueError(f"filter {op} is not supported")


# ---------------------------------------------------------------- checking a description
def _table_names(name: Any) -> set[str]:
    """Ways a table is written before a column: "kaggle.customers" or "customers"."""
    full = str(name or "").strip().lower()
    return {full, full.split(".")[-1]} - {""}


def check(spec: Any, fields: list[JsonDict], lookup: Lookup | None = None, table: Any = None) -> JsonDict:
    """A clean copy of the description, or QueryError with what is wrong. Joined columns come back named
    "<alias>.<column>". `table`: the chart's own table, so its columns may be written "table.column" too."""
    if not isinstance(spec, dict):
        raise QueryError("The query must be an object with metric, column, group_by, filters, sort and limit.")
    by_name = {f["name"].lower(): dict(f) for f in fields}  # every usable column, joined ones as alias.column
    # "<table>.<column>" (with or without schema): "" = the chart's own table, else a join's alias
    prefixes: dict[str, str] = {n: "" for n in _table_names(table)}

    def names() -> str:
        return ", ".join(f["name"] for f in by_name.values())

    def col(name: Any, what: str) -> JsonDict:
        if name in (None, ""):
            raise QueryError(f'{what[0].upper() + what[1:]} needs a column (add "column"). The table has: {names()}.')
        want = str(name).strip().lower()
        f = by_name.get(want)
        if f is None and "." in want:  # "kaggle.customers.customer_city", "customers.customer_city"
            owner, _, column = want.rpartition(".")
            if owner in prefixes:
                f = by_name.get(f"{prefixes[owner]}.{column}" if prefixes[owner] else column)
        if f is None:  # a joined column named without its table, when only one joined table has it
            found = [g for k, g in by_name.items() if "." in k and k.split(".", 1)[1] == want]
            f = found[0] if len(found) == 1 else None
        if f is None:
            raise QueryError(f"Unknown column '{name}' for {what}. The table has: {names()}.")
        return f

    joins = _check_joins(spec.get("joins"), by_name, col, lookup, prefixes)

    metric = str(spec.get("metric") or "").lower()
    if metric not in METRICS:
        raise QueryError(f"Unknown metric '{spec.get('metric')}'. Use one of: {', '.join(METRICS)}.")
    out: JsonDict = {"metric": metric, "column": None, "group_by": [], "filters": [], "sort": None, "limit": None}
    if spec.get("formula") not in (None, ""):
        out.update(_formula_measure(metric, spec, col))
    elif metric not in ("count", "rows"):
        f = col(spec.get("column"), f"the {metric}")
        if metric in NUMERIC_ONLY and kind_of(f) != "number":
            raise QueryError(f"'{f['name']}' is not a number column, so it cannot be used for {metric}.")
        _distinct_amount(metric, f, by_name)
        out["column"] = f["name"]
    if spec.get("as") not in (None, ""):
        out["as"] = _shape(spec.get("as"))
    if spec.get("stacked") not in (None, "", False, "none"):
        stack = {"stacked": "stacked", "true": "stacked", "100%": "normalized", "normalized": "normalized"}.get(
            str(spec["stacked"]).strip().lower()
        )
        if stack is None:
            raise QueryError("stacked must be stacked, 100% or none.")
        out["stacked"] = stack
    more = spec.get("more") or []
    more = more if isinstance(more, list) else [more]
    if more and metric == "rows":
        raise QueryError('"more" adds measures to a summary; it cannot be used with metric "rows".')
    if len(more) > MAX_MORE:
        raise QueryError(f"At most {MAX_MORE + 1} measures in one chart.")
    for x in more:
        if not isinstance(x, dict):
            raise QueryError('Each of "more" must be like {"metric": "sum", "column": "amount"}.')
        mx = str(x.get("metric") or "").lower()
        if mx not in METRICS or mx == "rows":
            raise QueryError(f"Unknown metric '{x.get('metric')}' in \"more\". Use one of: {', '.join(METRICS[:-1])}.")
        item: JsonDict = {"metric": mx, "column": None}
        if x.get("formula") not in (None, ""):
            item.update(_formula_measure(mx, x, col))
        elif mx != "count":
            f = col(x.get("column"), f"the {mx}")
            if mx in NUMERIC_ONLY and kind_of(f) != "number":
                raise QueryError(f"'{f['name']}' is not a number column, so it cannot be used for {mx}.")
            _distinct_amount(mx, f, by_name)
            item["column"] = f["name"]
        if x.get("as") not in (None, ""):
            item["as"] = _shape(x.get("as"))
        if any((y["metric"], y["column"], y.get("formula")) == (mx, item["column"], item.get("formula"))
               for y in measures(out)):  # fmt: skip
            raise QueryError(f"The measure {mx} {item['column'] or ''} is listed twice.".replace("  ", " "))
        out.setdefault("more", []).append(item)
    groups = spec.get("group_by") or []
    if not isinstance(groups, list):
        groups = [groups]
    if len(groups) > MAX_GROUPS:
        raise QueryError(f"Group by at most {MAX_GROUPS} columns.")
    if groups and metric == "rows":
        raise QueryError("Grouping needs a metric such as count or sum.")
    for g in groups:
        g = g if isinstance(g, dict) else {"column": g}
        f = col(g.get("column"), "group by")
        item = {"column": f["name"]}
        if kind_of(f) == "date":
            item["unit"] = _unit(g.get("unit"), "month", GROUP_UNITS)
        out["group_by"].append(item)
    for flt in spec.get("filters") or []:
        out["filters"].append(_check_filter(flt, col))
    sort = spec.get("sort")
    if sort:
        if not isinstance(sort, dict):
            raise QueryError('sort must be like {"by": "metric", "direction": "desc"}.')
        direction = str(sort.get("direction") or "desc").lower()
        if direction not in ("asc", "desc"):
            raise QueryError("sort direction must be asc or desc.")
        by = str(sort.get("by") or "metric")
        grouped = [g["column"].lower() for g in out["group_by"]]
        if (
            by.lower() in METRIC_WORDS
            or by.lower() == metric
            or (out["column"] and by.lower() == out["column"].lower() and by.lower() not in grouped)
        ):  # "sum", "total", or the summed column itself: all mean the metric
            if metric == "rows":
                raise QueryError("There is no metric to sort by; sort by a column instead.")
            out["sort"] = {"by": "metric", "direction": direction}
        else:
            f = col(by, "sort")
            if metric != "rows" and f["name"] not in [g["column"] for g in out["group_by"]]:
                raise QueryError("Sort by the metric or by one of the group-by columns.")
            out["sort"] = {"by": f["name"], "direction": direction}
    limit: Any = spec.get("limit")
    if limit not in (None, "", 0):
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise QueryError("limit must be a whole number.") from None
        if not 1 <= limit <= MAX_LIMIT:
            raise QueryError(f"limit must be between 1 and {MAX_LIMIT}.")
        out["limit"] = limit
    then = str(spec.get("then_sort") or "").strip().lower()
    if then:
        then = {"ascending": "asc", "descending": "desc", "lowest first": "asc", "highest first": "desc"}.get(
            then, then
        )
        if then not in ("asc", "desc"):
            raise QueryError("then_sort must be asc or desc.")
        if not (out["sort"] and out["sort"]["by"] == "metric" and out["limit"]):
            raise QueryError("then_sort only re-orders a top N: it needs sort by the metric and a limit.")
        if then != out["sort"]["direction"]:
            out["then_sort"] = then
    if joins:
        out["joins"] = joins
        _repeated_rows(out, by_name)
    if out.get("stacked") and len(measures(out)) < 2 and len(out["group_by"]) < 2:
        raise QueryError(
            "stacked needs two or more series: a second group_by (for example the segment) or a second measure. "
            "With one series there is nothing to stack."
        )
    return out


def _formula_measure(metric: str, x: JsonDict, col: Callable[[Any, str], JsonDict]) -> JsonDict:
    """{"formula": "quantity * unit_price"(, "label")} for a measure that calculates; checked."""
    if metric not in FORMULA_METRICS:
        raise QueryError(f"A formula can be used with {', '.join(FORMULA_METRICS)}, not {metric}.")
    tree = parse_formula(x["formula"], col)
    if x.get("column") not in (None, "") and col(x["column"], "the formula")["name"] not in formula_columns(tree):
        raise QueryError('Give either "column" or "formula" for a measure, not both.')
    out: JsonDict = {"formula": formula_text(tree)}  # a column that is part of the formula is the formula's
    label = str(x.get("label") or "").strip()
    if label:
        out["label"] = label[:60]
    return out


def _distinct_amount(metric: str, f: JsonDict, by_name: dict[str, JsonDict]) -> None:
    """ "distinct" of an amount (price, value: a decimal) counts different amounts, never a number of orders or items.
    Live (BUG-42 re-test): "order count" became "Number of different order_items.price"."""
    if metric != "distinct" or not any(x in str(f.get("base_type")) for x in ("Decimal", "Float")):
        return
    keys = [g["name"] for g in by_name.values() if _is_key(g) or re.search(r"(^|_)id$", g["name"], re.I)]
    raise QueryError(
        f"'{f['name']}' is an amount, so \"distinct\" would count how many different amounts there are, not how "
        'many orders or items. To count things use "distinct" on their id column'
        + (f" ({', '.join(keys[:6])})" if keys else "")
        + ', or "count" when nothing is joined.'
    )


def measures(spec: JsonDict) -> list[JsonDict]:
    """Every measure of a description, the first one included: [{"metric", "column"(, "as")}] ([] for rows)."""
    if spec.get("metric") in (None, "rows"):
        return []
    first = {"metric": spec["metric"], "column": spec.get("column")}
    for k in ("formula", "label", "as"):
        if spec.get(k):
            first[k] = spec[k]
    return [first, *(spec.get("more") or [])]


def measure_columns(x: JsonDict) -> list[str]:
    """The columns one measure reads: its column, or the columns of its formula."""
    if x.get("formula"):
        return [t for t in re.findall(r"[A-Za-z_][\w.]*", str(x["formula"]))]
    return [str(x["column"])] if x.get("column") else []


def _shape(raw: Any) -> str:
    shape = str(raw).strip().lower()
    shape = {"bars": "bar", "column": "bar", "columns": "bar", "lines": "line"}.get(shape, shape)
    if shape not in SERIES_SHAPES:
        raise QueryError(f"'as' must be one of: {', '.join(SERIES_SHAPES)}.")
    return shape


def _repeated_rows(spec: JsonDict, by_name: dict[str, JsonDict]) -> None:
    """A join to a table with several rows per row of the chart (orders -> order_payments) repeats the chart's rows:
    a count would count payments, a sum of an order column would add each order once per payment. Refused, with
    the measure that is right ("distinct" of the key). Seen in QA: "orders" counted payment rows."""
    for j in spec["joins"]:
        left, right = by_name.get(j["left"].lower()), by_name.get(f"{j['alias']}.{j['right']}".lower())
        if not (left and right and left.get("id") and right.get("fk_target_field_id") == left.get("id")):
            continue  # not one-to-many: each chart row meets at most one joined row
        owner = j["left"].split(".")[0] + "." if "." in j["left"] else ""
        for x in measures(spec):
            column = str(x.get("column") or x.get("formula") or "")
            cols = measure_columns(x)
            joined = bool(cols) and all(c.lower().startswith(j["alias"].lower() + ".") for c in cols)
            if x["metric"] == "count" or (x["metric"] in ("sum", "avg") and not joined):
                what = (f"a count would count {j['table']} rows" if x["metric"] == "count"
                        else f"the {x['metric']} of {column} would take each value once per {j['table']} row")  # fmt: skip
                raise QueryError(
                    f"{j['table']} has several rows for each {j['left']}, so this join repeats the chart's rows: "
                    f"{what}, not once per {j['left']}. To count the chart's own "
                    f'rows use {{"metric": "distinct", "column": "{owner}{j["left"].split(".")[-1]}"}}; to measure '
                    f"{j['table']} use one of its columns; or leave the join out if it is not needed."
                )


def _check_joins(
    raw: Any, by_name: dict[str, JsonDict], col: Any, lookup: Lookup | None, prefixes: dict[str, str]
) -> list[JsonDict]:
    """Checked joins; each adds its table's columns to by_name as "<alias>.<column>". A join may use a table joined
    after it in the list: they are put in an order where each one's left column is already there."""
    if raw in (None, "", []):
        return []
    raw = raw if isinstance(raw, list) else [raw]
    if lookup is None:
        raise QueryError("Joins are not possible here.")
    if len(raw) > MAX_JOINS:
        raise QueryError(f"Join at most {MAX_JOINS} tables.")
    out: list[JsonDict] = []
    waiting = list(raw)
    while waiting:
        failed: list[tuple[Any, QueryError]] = []
        for j in waiting:
            try:
                out.append(_check_join(j, by_name, col, lookup, prefixes, out))
            except QueryError as e:
                failed.append((j, e))
        if len(failed) == len(waiting):  # nothing more joins: the first problem is the answer
            raise failed[0][1]
        waiting = [j for j, _ in failed]
    return out


def _check_join(
    j: Any, by_name: dict[str, JsonDict], col: Any, lookup: Lookup, prefixes: dict[str, str], out: list[JsonDict]
) -> JsonDict:
    """One join, checked against the columns known so far."""
    if not isinstance(j, dict):
        raise QueryError('Each join must be like {"table": "customers", "left": "customer_id", "right": "id"}.')
    key = j.get("table_id") if isinstance(j.get("table_id"), int) else j.get("table")
    t = lookup(key) if key not in (None, "") else None
    if t is None:
        raise QueryError(f"Unknown table '{j.get('table')}' to join. Use a table from get_tables.")
    alias = str(j.get("alias") or t["name"].split(".")[-1]).strip()[:60]
    taken, n, base = {x["alias"].lower() for x in out}, 2, alias
    while alias.lower() in taken:
        alias, n = f"{base}{n}", n + 1
    left = col(j.get("left"), f"the join with {t['name']}")
    want = str(j.get("right") or "").strip().lower().split(".")[-1]
    right = next((f for f in t["fields"] if f["name"].lower() == want), None)
    if right is None:
        raise QueryError(
            f"Unknown column '{j.get('right')}' in {t['name']} for the join. It has: "
            + ", ".join(f["name"] for f in t["fields"])
            + "."
        )
    if kind_of(left) != kind_of(right):
        raise QueryError(
            f"'{left['name']}' ({kind_of(left)}) cannot be joined to '{right['name']}' ({kind_of(right)}): "
            "join columns must hold the same kind of value (usually an id). An id that is a number in one table and "
            "text in the other means the tables do not share these ids (often two separate data sets): they cannot "
            "be linked, with SQL either. Tell the user that plainly; do not offer SQL for it."
        )
    if _is_key(left) and _is_key(right) and not _linked(left, right):  # orders.id = products.id: unrelated numbers
        points = [g["name"] for g in t["fields"] if g.get("fk_target_field_id")]
        raise QueryError(
            f"'{left['name']}' and {t['name']}.{right['name']} are id columns that do not belong together, so this "
            f"join would match unrelated rows. Join on a column that points to {t['name']} (a foreign key such as "
            f"{_singular(t['name'])}_id → {t['name']}.{right['name']}). If the chart's table has none, start the chart "
            f"from the table that links them (the one with a {_singular(t['name'])}_id column)"
            + (f"; {t['name']} itself points on through: {', '.join(points)}." if points else ".")
        )
    for f in t["fields"]:
        by_name[f"{alias}.{f['name']}".lower()] = dict(f, name=f"{alias}.{f['name']}")
    for written in _table_names(t["name"]) | {alias.lower()}:
        prefixes.setdefault(written, alias.lower())  # the first join of a table answers to its name
    return {"table": t["name"], "table_id": t["table_id"], "alias": alias, "left": left["name"],
            "right": right["name"]}  # fmt: skip


def _is_key(f: JsonDict) -> bool:
    """An id column, as Metabase knows it: a table's own key or a link to another table's key."""
    return f.get("semantic_type") in ("type/PK", "type/FK") or bool(f.get("fk_target_field_id"))


def _linked(a: JsonDict, b: JsonDict) -> bool:
    """Metabase records that these two columns belong together: one points to the other, or both point to the same
    key (order_items.order_id and order_payments.order_id)."""
    ta, tb = a.get("fk_target_field_id"), b.get("fk_target_field_id")
    return bool((ta and ta == b.get("id")) or (tb and tb == a.get("id")) or (ta and ta == tb))


def _singular(table: str) -> str:
    name = table.split(".")[-1]
    return name[:-3] + "y" if name.endswith("ies") else name[:-1] if name.endswith("s") else name


def _check_filter(flt: Any, col: Any) -> JsonDict:
    if not isinstance(flt, dict):
        raise QueryError('Each filter must be like {"column": "city", "op": "=", "values": ["Mumbai"]}.')
    f = col(flt.get("column"), "a filter")
    op = str(flt.get("op") or "=").strip().lower()
    op = OP_ALIASES.get(op, op)
    if op not in OPS:
        raise QueryError(f"Unknown filter '{op}'. Use one of: {', '.join(OPS)}.")
    values = flt.get("values")
    if values is None and "value" in flt:
        values = [flt["value"]]
    values = values if isinstance(values, list) else ([] if values is None else [values])
    kind = kind_of(f)
    item: JsonDict = {"column": f["name"], "op": op, "values": []}
    if kind == "text" and str(flt.get("user_wrote") or "").strip():  # the user's word for the value (values.py)
        item["user_wrote"] = str(flt["user_wrote"]).strip()[:100]
    if op in ("last", "this"):
        if kind != "date":
            raise QueryError(f"'{op}' only works on date columns; '{f['name']}' is not a date.")
        raw = str(flt.get("unit") or "")
        n = re.match(r"^\s*(\d+)\s*([a-z]+)\s*$", raw.lower())
        if n:  # "90days": the number came inside the unit
            raw, values = n.group(2), values or [n.group(1)]
        item["unit"] = _unit(raw, "day")
        if op == "last":
            values = values or [1]  # "last month" with no number (live: six tries): the one before this one
            if len(values) != 1 or not str(values[0]).isdigit() or int(values[0]) < 1:
                raise QueryError("'last' needs one whole number, for example last 30 days.")
            item["values"] = [int(values[0])]
        return item
    if op in ("is-empty", "not-empty"):
        return item
    if not values:
        raise QueryError(f"The filter on '{f['name']}' needs a value.")
    if kind == "date" and op in ("=", "between") and values:  # "2017", "March 2018", "Q3 2017": that whole period
        p = periods.read(values[0] if len(values) == 1 else f"{values[0]} to {values[1]}")
        if p is not None and p["kind"] == "range":
            if p["start"] == p["end"] and op == "=":
                values = [p["start"]]
            else:
                op, values = "between", [p["start"], p["end"]]
            item["op"] = op
        elif p is not None:  # "last 12 months" given as a value: the relative filter it means
            return {"column": f["name"], "values": [], **periods.to_filter(p)}
    if op == "between" and len(values) != 2:
        raise QueryError("'between' needs exactly two values: from and to.")
    if op in (">", ">=", "<", "<=", "contains") and len(values) != 1:
        raise QueryError(f"'{op}' needs exactly one value.")
    if op == "contains" and kind != "text":
        raise QueryError("'contains' only works on text columns.")
    if kind == "number":
        try:
            values = [float(v) if "." in str(v) else int(v) for v in values]
        except (TypeError, ValueError):
            raise QueryError(f"'{f['name']}' is a number column, so its filter values must be numbers.") from None
    else:
        values = [str(v) for v in values]
    item["values"] = values
    return item


# ---------------------------------------------------------------- description -> MBQL
def _opts(**extra: Any) -> JsonDict:
    return {"lib/uuid": str(uuid.uuid4()), **extra}


def _ref(f: JsonDict, unit: str | None = None) -> list[Any]:
    base = f.get("base_type") or "type/*"
    o = _opts(**{"base-type": base, "effective-type": f.get("effective_type") or base})
    if f.get("join-alias"):
        o["join-alias"] = f["join-alias"]
    if unit:
        o["temporal-unit"] = unit
    return ["field", o, f["id"]]


def build(
    spec: JsonDict, table_id: int, database_id: int, fields: list[JsonDict], lookup: Lookup | None = None
) -> JsonDict:
    """A complete query-builder query (MBQL) for a CHECKED description."""
    by_name = {f["name"]: f for f in fields}
    stage: JsonDict = {"lib/type": "mbql.stage/mbql", "source-table": table_id}
    for j in spec.get("joins") or []:
        t = lookup(j["table_id"]) if lookup else None
        if t is None:
            raise QueryError(f"The table {j['table']} is no longer there to join.")
        right = next((f for f in t["fields"] if f["name"] == j["right"]), None)
        if right is None:
            raise QueryError(f"The column {j['right']} is no longer in {j['table']}.")
        for f in t["fields"]:
            by_name[f"{j['alias']}.{f['name']}"] = dict(f, **{"join-alias": j["alias"]})
        stage.setdefault("joins", []).append({
            "lib/type": "mbql/join", "lib/options": _opts(), "alias": j["alias"], "strategy": "left-join",
            "fields": "all" if spec["metric"] == "rows" else "none",
            "conditions": [["=", _opts(), _ref(by_name[j["left"]]), _ref(by_name[f"{j['alias']}.{j['right']}"])]],
            "stages": [{"lib/type": "mbql.stage/mbql", "source-table": t["table_id"]}],
        })  # fmt: skip
    agg_uuid = None
    for x in measures(spec):
        o = _opts()
        agg_uuid = agg_uuid or o["lib/uuid"]  # sort "metric" = the first measure
        if x.get("label"):
            o["display-name"] = x["label"]
        if x["metric"] == "count":
            agg = ["count", o]
        elif x.get("formula"):
            agg = [x["metric"], o, _formula_mbql(x["formula"], by_name)]
        else:
            agg = [x["metric"], o, _ref(by_name[x["column"]])]
        stage.setdefault("aggregation", []).append(agg)
    if spec["group_by"]:
        stage["breakout"] = [_ref(by_name[g["column"]], g.get("unit")) for g in spec["group_by"]]
    if spec["filters"]:
        stage["filters"] = [_filter(flt, by_name[flt["column"]]) for flt in spec["filters"]]
    if spec["sort"]:
        s = spec["sort"]
        if s["by"] == "metric":
            target = ["aggregation", _opts(), agg_uuid]
        else:
            unit = next((g.get("unit") for g in spec["group_by"] if g["column"] == s["by"]), None)
            target = _ref(by_name[s["by"]], unit)
        stage["order-by"] = [[s["direction"], _opts(), target]]
    if spec["limit"]:
        stage["limit"] = spec["limit"]
    stages = [stage]
    if spec.get("then_sort"):  # the top N picked above, shown in the other order
        first = measures(spec)[0]
        kind = (
            "type/Integer"
            if first["metric"] in ("count", "distinct")
            else (
                "type/Float"
                if first["metric"] == "avg" or first.get("formula")
                else by_name[first["column"]].get("base_type") or "type/Float"
            )
        )
        ref = ["field", {"lib/uuid": str(uuid.uuid4()), "base-type": kind}, result_columns(spec)[1][0]]
        stages.append({"lib/type": "mbql.stage/mbql", "order-by": [[spec["then_sort"], _opts(), ref]]})
    return {"lib/type": "mbql/query", "database": database_id, "stages": stages}


def _formula_mbql(text: str, by_name: dict[str, JsonDict]) -> list[Any]:
    """MBQL for a CHECKED formula: ["*", opts, ["field", ...], ["field", ...]]."""

    def look(name: Any, _what: str) -> JsonDict:
        f = by_name.get(str(name))
        if f is None:
            raise QueryError(f"The column {name} is no longer there.")
        return dict(f, name=str(name))

    def walk(t: Formula) -> Any:
        if isinstance(t, dict):
            return _ref(by_name[t["name"]])
        if isinstance(t, list):
            return [t[0], _opts(), walk(t[1]), walk(t[2])]
        return t

    return walk(parse_formula(text, look))


def _filter(flt: JsonDict, f: JsonDict) -> list[Any]:
    op, vals, ref = flt["op"], flt["values"], _ref(f)
    if op == "last":
        return ["time-interval", _opts(), ref, -vals[0], flt["unit"]]
    if op == "this":
        return ["time-interval", _opts(), ref, "current", flt["unit"]]
    if op in ("is-empty", "not-empty"):
        return [op, _opts(), ref]
    if op == "contains":
        return ["contains", _opts(**{"case-sensitive": False}), ref, vals[0]]
    if op == "=" and len(vals) > 1:
        return ["in", _opts(), ref, *vals]
    if op == "!=" and len(vals) > 1:
        return ["not-in", _opts(), ref, *vals]
    return [op, _opts(), ref, *vals]


# ---------------------------------------------------------------- description -> words
def describe(spec: JsonDict) -> str:
    """One plain sentence, e.g. 'Sum of amount by created_at (month), where city is Mumbai, top 5 by the metric'."""
    parts = [
        _METRIC_WORDS[x["metric"]]
        + (f" {x['column']}" if x.get("column") else "")
        + (f" {x['formula'].replace(' * ', ' × ')}" if x.get("formula") else "")
        + (f' (named "{x["label"]}")' if x.get("label") else "")
        + (f" (as {x['as']})" if x.get("as") else "")
        for x in measures(spec)
    ] or [_METRIC_WORDS["rows"]]
    text = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    if spec["group_by"]:
        text += " by " + " and ".join(
            g["column"] + (f" ({UNIT_WORDS.get(g['unit'], g['unit'])})" if g.get("unit") else "")
            for g in spec["group_by"]
        )
    if spec["filters"]:
        text += ", where " + " and ".join(_filter_words(f) for f in spec["filters"])
    s, limit = spec.get("sort"), spec.get("limit")
    if s and limit and s["by"] == "metric":
        text += f", {'top' if s['direction'] == 'desc' else 'bottom'} {limit}"
        if spec.get("then_sort"):
            text += f", shown {'lowest' if spec['then_sort'] == 'asc' else 'highest'} first"
    else:
        if s:
            target = "the " + ("metric" if s["by"] == "metric" else s["by"])
            text += f", sorted by {target} ({'highest' if s['direction'] == 'desc' else 'lowest'} first)"
        if limit:
            text += f", first {limit} rows"
    for j in spec.get("joins") or []:
        text += f", joining {j['table']} on {j['left']} = {j['alias']}.{j['right']}"
    if spec.get("stacked"):
        text += ", bars stacked" + (" to 100%" if spec["stacked"] == "normalized" else "")
    return text


def _filter_words(f: JsonDict) -> str:
    op, vals = f["op"], [str(v) for v in f["values"]]
    if op == "last":
        if vals[0] == "1":  # live: "in the last 1 month" (the previous finished month)
            return f"{f['column']} is last {f['unit']}"
        return f"{f['column']} is in the last {vals[0]} {f['unit']}s"
    if op == "this":
        return f"{f['column']} is in this {f['unit']}"
    if op == "between":
        p = periods.of_filter(f)
        shown = periods.words(p) if p is not None else ""
        if shown and " to " not in shown:  # a whole year, month or quarter
            return f"{f['column']} is in {shown}"
        return f"{f['column']} is between {vals[0]} and {vals[1]}"
    if op in ("is-empty", "not-empty"):
        return f"{f['column']} {_OP_WORDS[op]}"
    joined = vals[0] if len(vals) == 1 else ", ".join(vals[:-1]) + " or " + vals[-1]
    return f"{f['column']} {_OP_WORDS[op]} {joined}"


def result_columns(spec: JsonDict) -> tuple[list[str], list[str]]:
    """(group-by column names, metric column names) the query returns, for the chart's axis settings."""
    names = [g["column"].split(".")[-1] for g in spec["group_by"]] + [
        "count" if x["metric"] == "distinct" else str(x["metric"]) for x in measures(spec)
    ]
    seen: dict[str, int] = {}
    for i, n in enumerate(names):  # Metabase names a repeated column seller_id_2
        seen[n] = seen.get(n, 0) + 1
        if seen[n] > 1:
            names[i] = f"{n}_{seen[n]}"
    dims = len(spec["group_by"])
    return names[:dims], names[dims:]


def series_shapes(spec: JsonDict) -> dict[str, str]:
    """{result column: "line"} for measures drawn their own way (a combo chart: orders as bars, revenue as a line)."""
    _, names = result_columns(spec)
    return {n: x["as"] for n, x in zip(names, measures(spec)) if x.get("as")}
