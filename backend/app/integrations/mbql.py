"""Query-builder charts, in plain terms.

Metabase saves a query-builder chart as "MBQL" (its own query format, with ids and uuids). Gemini never edits MBQL.
Instead both sides use a SIMPLE description of the query:

    {
      "metric": "sum",                       count | sum | avg | min | max | distinct | rows (no summary, just rows)
      "column": "amount",                    the column the metric uses (not needed for count / rows)
      "group_by": [{"column": "created_at", "unit": "month"}],   0-2 columns; unit only for date columns
      "filters": [{"column": "city", "op": "=", "values": ["Mumbai", "Pune"]}],
      "sort": {"by": "metric", "direction": "desc"},             by "metric" or a group-by column; or null
      "limit": 5                              or null
    }

read() turns a chart's MBQL into this description (None if the chart uses things it cannot express, such as joins or
custom columns), check() finds mistakes in a description, build() makes MBQL from it, and describe() says it in words.
No requests here: the caller passes the table's columns (from Metabase's metadata).
"""

import re
import uuid
from typing import Any

from app.core.types import JsonDict

METRICS = ("count", "sum", "avg", "min", "max", "distinct", "rows")
NUMERIC_ONLY = ("sum", "avg")
DATE_UNITS = ("day", "week", "month", "quarter", "year")
OPS = ("=", "!=", ">", ">=", "<", "<=", "between", "contains", "is-empty", "not-empty", "last", "this")
# words Gemini (or a person) often uses for the same thing: accepted, so a near miss costs no extra round trip
OP_ALIASES = {"==": "=", "equals": "=", "is": "=", "<>": "!=", "not": "!=", "past": "last", "previous": "last",
              "in the last": "last", "current": "this"}  # fmt: skip
METRIC_WORDS = ("metric", "value", "total", "result")  # "sort by the total" = by the metric


def _unit(raw: Any, default: str) -> str:
    """'days' -> 'day', 'Months' -> 'month'. Unknown units are refused with the list."""
    unit = str(raw or default).strip().lower()
    unit = {"daily": "day", "weekly": "week", "monthly": "month", "quarterly": "quarter", "yearly": "year"}.get(
        unit, unit
    )
    if unit not in DATE_UNITS and unit.endswith("s") and unit[:-1] in DATE_UNITS:
        unit = unit[:-1]
    if unit not in DATE_UNITS:
        raise QueryError(f"Unknown date unit '{raw}'. Use one of: {', '.join(DATE_UNITS)}.")
    return unit


MAX_GROUPS = 2
MAX_LIMIT = 2000
_STAGE_KEYS = {
    "lib/type",
    "source-table",
    "aggregation",
    "breakout",
    "filters",
    "order-by",
    "limit",
    "lib/stage-metadata",
}
_METRIC_WORDS = {"count": "Count of rows", "sum": "Sum of", "avg": "Average of", "min": "Minimum of", "max": "Maximum of",
                 "distinct": "Number of different", "rows": "Rows"}  # fmt: skip
_OP_WORDS = {"=": "is", "!=": "is not", ">": "is more than", ">=": "is at least", "<": "is less than",
             "<=": "is at most", "contains": "contains", "is-empty": "is empty", "not-empty": "is not empty"}  # fmt: skip


class QueryError(ValueError):
    """A description that cannot become a valid query; the message says why, in plain words."""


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
    stages = q.get("stages")
    if isinstance(stages, list) and len(stages) == 1 and stages[0].get("lib/type") == "mbql.stage/mbql":
        return stages[0]
    return None


# ---------------------------------------------------------------- MBQL -> description
def read(dataset_query: JsonDict, fields: list[JsonDict]) -> JsonDict | None:
    """The simple description of a query-builder query, or None when it uses something it cannot express."""
    st = _stage(dataset_query)
    if st is None or set(st) - _STAGE_KEYS:
        return None
    by_id = {f["id"]: f for f in fields}
    try:
        aggs = st.get("aggregation") or []
        if len(aggs) > 1:
            return None
        spec: JsonDict = {"metric": "rows", "column": None, "group_by": [], "filters": [], "sort": None, "limit": None}
        agg_uuid = None
        if aggs:
            a = aggs[0]
            if a[0] not in METRICS or a[0] == "rows":
                return None
            spec["metric"], agg_uuid = a[0], a[1].get("lib/uuid")
            if a[0] != "count":
                spec["column"] = _column(a[2], by_id)
            elif len(a) > 2:
                return None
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
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    if spec["metric"] == "rows" and spec["group_by"]:
        return None
    return spec


def _column(ref: Any, by_id: dict[int, JsonDict]) -> str:
    if not (isinstance(ref, list) and ref[0] == "field" and isinstance(ref[2], int) and ref[2] in by_id):
        raise ValueError("not a plain column of this table")
    return by_id[ref[2]]["name"]


def _read_filter(f: list[Any], by_id: dict[int, JsonDict]) -> JsonDict:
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
def check(spec: Any, fields: list[JsonDict]) -> JsonDict:
    """A clean copy of the description, or QueryError with what is wrong."""
    if not isinstance(spec, dict):
        raise QueryError("The query must be an object with metric, column, group_by, filters, sort and limit.")
    by_name = {f["name"].lower(): f for f in fields}
    names = ", ".join(f["name"] for f in fields)

    def col(name: Any, what: str) -> JsonDict:
        if name in (None, ""):
            raise QueryError(f'{what[0].upper() + what[1:]} needs a column (add "column"). The table has: {names}.')
        f = by_name.get(str(name).lower())
        if f is None:
            raise QueryError(f"Unknown column '{name}' for {what}. The table has: {names}.")
        return f

    metric = str(spec.get("metric") or "").lower()
    if metric not in METRICS:
        raise QueryError(f"Unknown metric '{spec.get('metric')}'. Use one of: {', '.join(METRICS)}.")
    out: JsonDict = {"metric": metric, "column": None, "group_by": [], "filters": [], "sort": None, "limit": None}
    if metric not in ("count", "rows"):
        f = col(spec.get("column"), f"the {metric}")
        if metric in NUMERIC_ONLY and kind_of(f) != "number":
            raise QueryError(f"'{f['name']}' is not a number column, so it cannot be used for {metric}.")
        out["column"] = f["name"]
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
            item["unit"] = _unit(g.get("unit"), "month")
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
    return out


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
    if op in ("last", "this"):
        if kind != "date":
            raise QueryError(f"'{op}' only works on date columns; '{f['name']}' is not a date.")
        raw = str(flt.get("unit") or "")
        n = re.match(r"^\s*(\d+)\s*([a-z]+)\s*$", raw.lower())
        if n:  # "90days": the number came inside the unit
            raw, values = n.group(2), values or [n.group(1)]
        item["unit"] = _unit(raw, "day")
        if op == "last":
            if len(values) != 1 or not str(values[0]).isdigit() or int(values[0]) < 1:
                raise QueryError("'last' needs one whole number, for example last 30 days.")
            item["values"] = [int(values[0])]
        return item
    if op in ("is-empty", "not-empty"):
        return item
    if not values:
        raise QueryError(f"The filter on '{f['name']}' needs a value.")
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
    if unit:
        o["temporal-unit"] = unit
    return ["field", o, f["id"]]


def build(spec: JsonDict, table_id: int, database_id: int, fields: list[JsonDict]) -> JsonDict:
    """A complete query-builder query (MBQL) for a CHECKED description."""
    by_name = {f["name"]: f for f in fields}
    stage: JsonDict = {"lib/type": "mbql.stage/mbql", "source-table": table_id}
    agg_uuid = None
    if spec["metric"] != "rows":
        o = _opts()
        agg_uuid = o["lib/uuid"]
        stage["aggregation"] = [["count", o]] if spec["metric"] == "count" else [
            [spec["metric"], o, _ref(by_name[spec["column"]])]
        ]  # fmt: skip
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
    return {"lib/type": "mbql/query", "database": database_id, "stages": [stage]}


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
    m = spec["metric"]
    text = _METRIC_WORDS[m] + (f" {spec['column']}" if spec.get("column") else "")
    if spec["group_by"]:
        text += " by " + " and ".join(
            g["column"] + (f" ({g['unit']})" if g.get("unit") else "") for g in spec["group_by"]
        )
    if spec["filters"]:
        text += ", where " + " and ".join(_filter_words(f) for f in spec["filters"])
    s, limit = spec.get("sort"), spec.get("limit")
    if s and limit and s["by"] == "metric":
        text += f", {'top' if s['direction'] == 'desc' else 'bottom'} {limit}"
    else:
        if s:
            target = "the " + ("metric" if s["by"] == "metric" else s["by"])
            text += f", sorted by {target} ({'highest' if s['direction'] == 'desc' else 'lowest'} first)"
        if limit:
            text += f", first {limit} rows"
    return text


def _filter_words(f: JsonDict) -> str:
    op, vals = f["op"], [str(v) for v in f["values"]]
    if op == "last":
        return f"{f['column']} is in the last {vals[0]} {f['unit']}{'s' if vals[0] != '1' else ''}"
    if op == "this":
        return f"{f['column']} is in this {f['unit']}"
    if op == "between":
        return f"{f['column']} is between {vals[0]} and {vals[1]}"
    if op in ("is-empty", "not-empty"):
        return f"{f['column']} {_OP_WORDS[op]}"
    joined = vals[0] if len(vals) == 1 else ", ".join(vals[:-1]) + " or " + vals[-1]
    return f"{f['column']} {_OP_WORDS[op]} {joined}"


def result_columns(spec: JsonDict) -> tuple[list[str], list[str]]:
    """(group-by column names, metric column names) the query returns, for the chart's axis settings."""
    metric_name = "count" if spec["metric"] == "distinct" else str(spec["metric"])
    return [g["column"] for g in spec["group_by"]], ([] if spec["metric"] == "rows" else [metric_name])
