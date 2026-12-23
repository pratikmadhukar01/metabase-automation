"""Gemini tools for building: add a filter, connect a filter, add a tab, add a heading/text, a new chart from scratch,
a new dashboard from scratch. All only save a proposal; app/changes/dashboard.py and build.py do the work.

Tables: new charts and dashboards may use every table the user may see in Metabase (tables.py). A new filter uses
a column of a table the dashboard's charts read (a filter on another table would connect to nothing).
"""

import json
import re
import uuid
from typing import Any

from app.ai.intent import wants
from app.ai.tools import tables as _tables
from app.ai.tools.context import Context, agrees_now, ask_for_names, mentioned, named_by_user
from app.ai.tools.duplicate import EMPTY_ASK
from app.ai.tools.sql import engine_of
from app.ai.tools.values import match_values
from app.changes.charts import ALLOWED_DISPLAY
from app.changes.dashboard import (
    FILTER_TYPES,
    FIRST_TAB,
    column_info,
    filter_kind,
    filter_links,
    filter_with,
)
from app.changes.dashboard import first_tab_name as default_first_tab
from app.changes.dashboard import linkable, new_param, picks_several, several_values, structure, text_boxes, type_name
from app.changes.filters import date_default, default_text, find_param
from app.changes.layout import signature
from app.core import periods
from app.core.types import JsonDict, ToolResult
from app.integrations import mbql
from app.integrations import metabase as m
from app.integrations.shapes import dashcard_for_chart, database_of, native_sql
from app.safety import sqlcheck
from app.services import memory

MAX_NEW_CHARTS = 6
MAX_TEXT = 500
TEXT_STYLES = ("heading", "text")
# "change the heading", "remove the note at the top": an existing heading or text box, not a new one
_CHANGE_TEXT = re.compile(
    r"\b(change|edit|update|rename|fix|replace|reword|rewrite|correct|remove|delete|drop|get rid of)\b"
    r".*\b(heading|header|text\s*box|note|banner|subtitle)s?\b",
    re.I,
)
_ADD_WORDS = re.compile(r"\b(add|new|another|insert|create|put)\b", re.I)


# ---------------------------------------------------------------- tables
def dashboard_table_list(ctx: Context, dashboard_id: int) -> list[JsonDict]:
    """[{database_id, table_id, name, fields}] for every table a chart on this dashboard reads (that the user may
    see in Metabase): where a new filter's column comes from."""
    ids: dict[int, set[Any]] = {}  # database -> table ids (query-builder charts)
    refs: dict[int, set[str]] = {}  # database -> tables as the SQL writes them
    for cid in ctx.charts_on(dashboard_id):
        card = m.get_card(cid)
        db, table, sql = database_of(card), mbql.table_of(card), native_sql(card)
        if db is None:
            continue
        if table is not None:
            ids.setdefault(db, set()).add(table)
        if sql:
            refs.setdefault(db, set()).update(sqlcheck.table_refs(sql, engine_of(db)))
    out = []
    for db in sorted(set(ids) | set(refs)):
        for t in _tables.tables_in(ctx, db):
            plain = t["name"].split(".")[-1].lower()
            names = {t["name"].lower(), f"{t['schema']}.{plain}".lower() if t["schema"] else plain}
            if t["table_id"] in ids.get(db, set()) or names & refs.get(db, set()):
                out.append(t)
    return out


def _columns(t: JsonDict) -> list[JsonDict]:
    return [{"name": f["name"], "kind": mbql.kind_of(f)} for f in t["fields"]]


def _find_table(ctx: Context, dashboard_id: int, table: str | None) -> JsonDict | str:
    """A table for a new chart: any table the user may see in Metabase."""
    tables = _tables.table_list(ctx, dashboard_id)
    if not tables:
        return "Metabase shows this user no tables, so nothing new can be built. An admin can give data access."
    if not table and len(tables) == 1:
        return tables[0]
    found = _tables.find(tables, table)
    if found is not None:
        return found
    names = [t["name"] for t in tables]
    more = f" and {len(names) - 60} more (get_tables)" if len(names) > 60 else ""
    if not table:
        return f'The chart needs "table" (beside "query", not inside it). Use one of: {", ".join(names[:60])}{more}.'
    return f"Unknown table '{table}'. Use one of: {', '.join(names[:60])}{more}."


def _twin_in_use(ctx: Context, dashboard_id: int, t: JsonDict, uses: str = "") -> str | None:
    """BUG-47: two schemas can hold a table of the same name (demo 'orders' and 'kaggle.orders'). A new chart on a
    dashboard whose charts read one of them must not quietly use the other: that counts a different data set under
    the same words. Allowed when the user named that table's schema, or when the chart needs a column only that table
    has (`uses`: the query or SQL; the user knows the data, never schemas: "late deliveries" can only be kaggle's)."""

    def key(x: JsonDict) -> tuple[Any, str, str]:
        return x["database_id"], str(x.get("schema") or "").lower(), _tables.plain_name(x)

    used = dashboard_table_list(ctx, dashboard_id)
    if any(key(u) == key(t) for u in used):
        return None
    twins = [u for u in used if key(u)[0] == key(t)[0] and key(u)[2] == key(t)[2]]
    if not twins:
        return None
    said = f"{ctx.said} {ctx.earlier}"
    if t.get("schema") and mentioned(str(t["schema"]), said):
        return None
    words = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", uses or "")}
    own = {str(f.get("name") or "").lower() for f in t.get("fields") or []}
    if any((own & words) - {str(f.get("name") or "").lower() for f in u.get("fields") or []} for u in twins):
        return None  # only this table holds what the chart needs
    return (
        f'"{t["name"]}" is not the table this dashboard uses: its charts read "{twins[0]["name"]}" (same name, other '
        f'schema "{twins[0].get("schema")}", different data). Use "{twins[0]["name"]}" instead.'
    )


_SALES_WORDS = re.compile(r"\b(revenue|sales?|sold|selling|turnover|gmv|income|earnings|takings|bikri|kamai)\b", re.I)


_PART_NAMED = [  # words in a title that name one part of a date, and the unit that groups by it
    (re.compile(r"\b(week ?days?|days? of (the )?week|day names?)\b", re.I), "day-of-week"),
    (re.compile(r"\b(hours? of (the )?day|time of (the )?day|hourly pattern)\b", re.I), "hour-of-day"),
    (re.compile(r"\b(months? of (the )?year|month names?)\b", re.I), "month-of-year"),
    (re.compile(r"\b(days? of (the )?month)\b", re.I), "day-of-month"),
    (re.compile(r"\b(weeks? of (the )?year)\b", re.I), "week-of-year"),
    (re.compile(r"\b(quarters? of (the )?year)\b", re.I), "quarter-of-year"),
]


def date_part_error(title: str, spec: JsonDict) -> str | None:
    """A title that names a part of a date ("Orders by Day of Week") over a chart grouped by something else of that
    date (per day): the title would not describe the data under it (live: weekday asked, a line per day offered)."""
    dated = [g for g in spec.get("group_by") or [] if isinstance(g, dict) and g.get("unit")]
    for rx, unit in _PART_NAMED:
        if rx.search(title or "") and dated and all(g["unit"] != unit for g in dated):
            g = dated[0]
            return (f'the title names the {mbql.UNIT_WORDS[unit]}, but the chart groups {g["column"]} by '
                    f'{mbql.UNIT_WORDS.get(g["unit"], g["unit"])}. Use "unit": "{unit}" (or a title that says what '
                    "it shows).")  # fmt: skip
    return None


def chart_period_error(ctx: Context, spec: JsonDict) -> str | None:
    """BUG-20: "only show 2017" became "this year". When the user names one period, the chart's date filter must be
    exactly that period (and must be there)."""
    if periods.find(ctx.said) is None:
        return None
    dated = [p for f in spec.get("filters") or [] if (p := periods.of_filter(f)) is not None]
    chosen = next((p for p in dated if periods.same(p, periods.find(ctx.said))), dated[0] if dated else None)

    def write(p: JsonDict) -> str:
        f = periods.to_filter(p)
        return (
            f'a filter on the date column with op "{f["op"]}"'
            + (f', unit "{f["unit"]}"' if "unit" in f else "")
            + (f", values {f['values']}" if f["values"] else "")
        )

    return periods.mismatch(ctx.said, chosen, write)


_QUANTITY = re.compile(r"(^|_)(quantity|qty|units|count)($|_)", re.I)  # not "unit" (unit_price)
_PRICE = re.compile(r"(^|_)(unit_?)?price($|_)|(^|_)rate($|_)|(^|_)mrp($|_)", re.I)


def list_table_sum(ctx: Context, dashboard_id: int, base: JsonDict, spec: JsonDict, title: str) -> str | None:
    """BUG-50: "revenue by product category" summed products.price, the catalogue's list prices. A table that other
    tables point to and that points to none itself (products, sellers: each item listed once) holds no sales; a sum
    of its numbers under a sales word is the wrong measure. Order tables that point to customers are not caught."""
    # a chart the user asked for by its own name (or said yes to) is not a stand-in (live: "yes" to three suggested
    # charts; revenue was refused, then "Order Status Breakdown" was blocked as if it replaced revenue)
    asked = f"{ctx.said} {ctx.last_reply if agrees_now(ctx) else ''}"
    if ctx.refused_measure and not re.search(rf"\b{re.escape(ctx.refused_measure)}", title, re.I) and not (
            title and mentioned(title, asked)):  # fmt: skip
        return (  # live re-test: "revenue" refused, then "Quantity sold" proposed under the user's request
            f"The user asked for {ctx.refused_measure}. Build {ctx.refused_measure} itself, the way the earlier "
            "answer says; if it truly cannot be built, reply in words: say why, and ASK whether another chart (for "
            "example units sold) would help. Do not propose a different chart in its place."
        )
    if spec.get("metric") != "sum" or not spec.get("column") or not _SALES_WORDS.search(f"{title} {ctx.said}"):
        return None
    found = _tables.tables_in(ctx, base["database_id"])
    table, column = base, str(spec["column"])
    if "." in column:  # a joined table's column: "products.price"
        alias, _, column = column.partition(".")
        j = next((j for j in spec.get("joins") or [] if str(j.get("alias")).lower() == alias.lower()), None)
        table = next((t for t in found if j and t["table_id"] == j.get("table_id")), base)
    if _QUANTITY.search(column) and re.search(r"\b(revenue|turnover|gmv|income|earnings|takings|kamai)\b", title, re.I):
        return (  # units sold shown as money
            f'"{column}" counts units, not money, so it cannot be shown as "{title}". Name the chart for what it '
            "counts, and only if the user asked for that."
        )
    own = {f.get("id") for f in table["fields"]} - {None}
    word = _SALES_WORDS.search(f"{ctx.said} {title}").group(0).lower()  # type: ignore[union-attr]
    qty = next((f["name"] for f in table["fields"] if _QUANTITY.search(f["name"])), None)
    if qty and _PRICE.search(column) and not _QUANTITY.search(column):  # unit price × quantity, not the price alone
        ctx.refused_measure = word  # it is built with the formula, never swapped for another measure
        return (  # a formula measure builds it without SQL
            f'"{column}" is a price per unit and "{table["name"]}" also has "{qty}", so {word} is {qty} × {column}. '
            f'Use a formula instead of column: "metric": "sum", "formula": "{_q(spec, qty)} * {spec["column"]}", '
            f'"label": "{word.capitalize()}".'
        )
    if any(f.get("fk_target_field_id") for f in table["fields"]):  # it points to others: an event or order table
        return None
    referrers = [t for t in found if any(f.get("fk_target_field_id") in own for f in t["fields"])]
    if not own or not referrers:
        return None
    names = ", ".join(f'"{t["name"]}"' for t in referrers)
    ctx.refused_measure = word
    return (
        f'"{table["name"]}" is a list table (each row listed once; {names} point to it), so a sum of its '
        f'"{column}" adds up list values, not {word}. Sales '
        f"are rows of {names}: sum a number column of that table and join \"{table['name']}\" for its details "
        "(for example the category). If the amount must be calculated, use a formula instead of column, for "
        'example "formula": "quantity * unit_price" (number columns of that table, with + - * /).'
    )


# BUG-43: "sort the Top 10 lowest first" kept limit 10 and sorted ascending: the 10 SMALLEST, under "Top 10"
_PICK_SMALLEST = re.compile(
    r"\bbottom\b|\b(lowest|smallest|least|fewest|worst|weakest)\b(?!\s+(first|to|on top|at the top)\b)", re.I
)


def top_n_flip(said: str, old: JsonDict | None, new: JsonDict, title: str) -> str | None:
    """A top N (sort by the metric, highest first, with a limit) turned into a bottom N, when the user only asked
    for the order. The rows themselves would change; then_sort keeps the top N and only re-orders them."""
    s = new.get("sort") or {}
    if not (s.get("by") == "metric" and s.get("direction") == "asc" and new.get("limit")) or _PICK_SMALLEST.search(
        said
    ):
        return None
    was = (old or {}).get("sort") or {}
    was_top = was.get("by") == "metric" and was.get("direction") == "desc" and (old or {}).get("limit")
    if not was_top and not re.search(r"\btop\b", f"{title} {said}", re.I):
        return None
    n = new["limit"]
    return (
        f"Sorting by the metric lowest first with limit {n} picks the {n} SMALLEST, not the top {n}. The user asked "
        f'only for the order: keep sort desc and limit {n}, and add then_sort "asc" (the top {n}, shown lowest '
        "first). Only if they asked for the smallest/bottom ones is a bottom N right."
    )


def every_measure_sum(ctx: Context, dashboard_id: int, base: JsonDict, spec: JsonDict, title: str) -> str | None:
    """list_table_sum for each measure of the chart (a second measure is checked like the first)."""
    for x in mbql.measures(spec) or [{"metric": spec.get("metric"), "column": spec.get("column")}]:
        wrong = list_table_sum(ctx, dashboard_id, base, dict(spec, metric=x["metric"], column=x["column"]), title)
        if wrong:
            return wrong
    return None


# BUG-42: "order count and revenue per month in one chart" was built with the count only, under a title naming both
_MEASURE = (
    r"(?:revenue|sales?|turnover|gmv|income|earnings|profit|orders?(?: count)?|order count|count|number of \w+|"
    r"customers|sellers|items|units|quantity|payment values?|payments?|average \w+|avg \w+|amount|spend)"
)
_TWO_MEASURES = re.compile(
    rf"\b({_MEASURE})\b(?:\s+(?!by\b|per\b|in\b|for\b|of\b|across\b)\w+){{0,2}}?\s+"  # not "orders by city and ..."
    rf"(?:and|&|vs\.?|versus|plus|compared (?:to|with)|against)\s+(?:the\s+|total\s+|their\s+)?({_MEASURE})\b"
    r"(?!\s+(?:mode|method|type|status|date|time|city|state|region|category|name|id|installments?)\b)",
    re.I,
)
_ONE_CHART = re.compile(
    r"\b(one|single|same|a combo|combined) (chart|graph|tile)\b|\btogether\b|\bcombo\b|\bin one\b|\bcompar(e|ing)\b|"
    r"\bvs\.?\b|\bversus\b|\bagainst\b|\bas a line\b|\bas bars\b",
    re.I,
)


def missing_measure(ctx: Context, spec: JsonDict, title: str, names: list[str]) -> str | None:
    """Two measures asked for in one chart (the title names both, or the user asked for them together), but fewer
    built. Chart names the user quoted are left out of the request first ("in Orders and Revenue show 2017")."""
    said = ctx.said
    for n in sorted(names, key=len, reverse=True):  # only a name that itself pairs two measures can mislead
        said = re.sub(re.escape(n), " ", said, flags=re.I) if n and _TWO_MEASURES.search(n) else said
    pair = _TWO_MEASURES.search(title) or (_ONE_CHART.search(said) and _TWO_MEASURES.search(said))
    have = len(mbql.measures(spec))
    if not pair or have >= 2 or pair.group(1).lower().rstrip("s") == pair.group(2).lower().rstrip("s"):
        return None
    a, b = pair.group(1), pair.group(2)
    return (
        f'The user asked for {a} and {b} in one chart, but this builds only one measure. Add the second with "more": '
        '[{"metric": ..., "column": ..., "as": "line"}] (display "combo" draws one as bars and one as a line). If '
        "it cannot be built, do not drop it quietly or keep a title that names it: tell the user which one and why."
    )


# "late", "on time", "delayed": a comparison of two dates (delivered after the estimate). v3 live: "Late Orders per
# Month" counted every order, while its explanation said "delivered after the estimated delivery date".
_TIMING = re.compile(
    r"\b(late|later than|delay(ed|s)?|overdue|on[- ]time|early|ahead of|behind schedule|missed)\b", re.I
)
_TIMING_COLUMN = re.compile(r"late|delay|overdue|on_?time|early", re.I)


# "item price plus freight", "quantity times unit price", "revenue net of discount": parts of a calculation
_CALC_WORD = r"(?:plus|including|incl\.?|inclusive of|times|multiplied by|minus|less|net of|after|\+|×|\*)"
_NOT_A_PART = {"id", "value", "values", "date", "name", "code", "prefix", "total", "count", "number", "amount", "key",
               "type", "status", "length", "lenght", "qty_id"}  # fmt: skip


_OPERAND_FILLER = {"the", "and", "item", "items", "each", "per", "its", "their", "our", "all", "line", "lines", "unit",
                   "sum", "avg", "average"}  # fmt: skip


def dropped_part(said: str, spec: JsonDict, fields: list[tuple[str, JsonDict]]) -> str | None:
    """A number column the user put in a calculation ("price plus freight") that no part of the query uses: refused,
    so it is never quietly left out (live: "item price plus freight" became a sum of price alone)."""
    if not said or not re.search(_CALC_WORD, said, re.I):
        return None
    used = {c.lower() for x in mbql.measures(spec) for c in mbql.measure_columns(x)}
    used |= {str(g["column"]).lower() for g in spec.get("group_by") or []}
    used |= {str(f["column"]).lower() for f in spec.get("filters") or []}

    def words_of(name: str) -> list[str]:
        return [w for w in re.split(r"[_\W]+", name.split(".")[-1].lower()) if len(w) > 2 and w not in _NOT_A_PART]

    covered = {w for c in used for w in words_of(c)}  # "price" is in the formula as unit_price
    every = {w[:5] for name, _ in fields for w in words_of(name)}
    for a, b in re.findall(rf"(\w+(?:\s+\w+)?)\s+{_CALC_WORD}\s+(\w+(?:\s+\w+)?)", said, re.I):
        for part in (a, b):  # "quantity times unit price": a part no column holds is said, never skipped
            words = [w for w in re.findall(r"[a-z]+", part.lower()) if len(w) > 2 and w not in _NOT_A_PART
                     and w not in _OPERAND_FILLER]  # fmt: skip
            if words and not any(w[:5] in every for w in words):
                return (
                    f'The user\'s calculation names "{part.strip()}", but no column here holds it, so it cannot be '
                    "calculated as asked. Do not build it without that part: tell the user it is not in the data "
                    "and ask how to go on (for example, if each row is one item, the sum of the price alone)."
                )
    for name, f in fields:
        short = name.split(".")[-1].lower()
        if mbql.kind_of(f) != "number" or name.lower() in used or short == "id" or short.endswith("_id") or (
                f.get("fk_target_field_id") or "PK" in str(f.get("semantic_type"))):  # fmt: skip
            continue
        for w in [w for w in words_of(name) if w not in covered]:
            near = rf"{_CALC_WORD}\W+(?:\w+\W+){{0,3}}?{w[:6]}\w*|\b{w[:6]}\w*\W+(?:\w+\W+){{0,2}}?{_CALC_WORD}"
            hit = re.search(near, said, re.I)
            if re.search(rf"\b{w[:6]}", said, re.I) and hit:
                return (
                    f'The user put "{name}" in the calculation ("{hit.group(0).strip()}"), but '
                    f'this query does not use it. Use a formula instead of column, for example "formula": '
                    f'"{_first_measure_column(spec)} + {name}". '
                    "Never leave out a part the user asked for."
                )
    return None


def unasked_formula(said: str, spec: JsonDict) -> str | None:
    """Every column of a formula must come from the user's words (or be the quantity and unit price of a sales
    measure). Live: asked for "quantity times unit price" on a table with no quantity, the AI built "price ×
    freight_value", a number that means nothing."""
    if not said:
        return None
    heard = {w[:5] for w in re.findall(r"[a-z]+", said.lower()) if len(w) > 2}
    sales = bool(_SALES_WORDS.search(said))
    for x in mbql.measures(spec):
        for c in mbql.measure_columns(x) if x.get("formula") else []:
            short = c.split(".")[-1]
            words = [w for w in re.split(r"[_\W]+", short.lower()) if len(w) > 2 and w not in _NOT_A_PART]
            if any(w[:5] in heard for w in words) or (sales and (_QUANTITY.search(short) or _PRICE.search(short))):
                continue
            return (
                f'The formula "{x["formula"]}" uses "{c}", which the user did not ask for. Calculate only with the '
                "parts they named. If a part they named is not in the data (for example there is no quantity "
                "column), say so and ask; never put another column in its place."
            )
    return None


def query_fields(lookup: Any, base_fields: list[JsonDict], spec: JsonDict) -> list[tuple[str, JsonDict]]:
    """Every column a query can use, as the query writes it: its table's, and "alias.column" of each join."""
    out = [(f["name"], f) for f in base_fields]
    for j in spec.get("joins") or []:
        t = lookup(j.get("table_id")) if lookup else None
        out += [(f"{j['alias']}.{f['name']}", f) for f in (t or {}).get("fields") or []]
    return out


def unpicked_condition(ctx: Context, dashboard_id: int, table: JsonDict, spec: JsonDict, words: str) -> str | None:
    """A chart named for late (or on-time) orders must pick them. The query builder cannot compare two columns, so
    unless a column itself says so (is_late, delay_days), it is built in SQL or the user is told."""
    found = _TIMING.search(words or "")
    if not found or _TIMING_COLUMN.search(
        json.dumps(spec.get("filters") or []) + json.dumps(spec.get("group_by") or [])
    ):
        return None
    return (
        f'The title says "{found.group(0)}", but nothing in this query picks those rows: it would count all of them '
        "under that name. Telling late from on time compares two dates (for example delivered vs estimated), which "
        "the query builder cannot do. " + _calculated_way(ctx, dashboard_id, table, "the date comparison")
    )


def _q(spec: JsonDict, column: str) -> str:
    """A column of the measure's table, written as the query writes it ("products.quantity" when joined)."""
    measured = str(spec.get("column") or "")
    return f"{measured.split('.')[0]}.{column}" if "." in measured else column


def sql_home(ctx: Context, dashboard_id: int, database_id: int | None = None) -> int | None:
    """The database a new SQL chart on this dashboard runs on (that one, when given), if the user may write SQL there;
    None when no SQL chart can be made here. Needs no SQL chart on the dashboard (live: "late deliveries" were
    offered in SQL, then refused, on a dashboard of query-builder charts)."""
    from app.ai.tools.sql import sql_databases

    try:
        dbs = [database_id] if database_id is not None else sql_databases(ctx, dashboard_id)
        return next((db for db in dbs if db is not None and _tables.can_write_sql(ctx, db)), None)
    except m.MetabaseError:
        return None


def sql_base(ctx: Context, dashboard_id: int, database_id: int | None = None) -> JsonDict | None:
    """The SQL chart on this dashboard a new SQL chart can start from (of that database, when given), if the user
    may write SQL there; None when no SQL chart can be made here."""
    for cid, c in ctx.charts_on(dashboard_id).items():
        card = m.get_card(cid)
        db = database_of(card)
        if native_sql(card) and (database_id is None or db == database_id) and _tables.can_write_sql(ctx, db):
            return c
    return None


def _first_measure_column(spec: JsonDict) -> str:
    """The column of the query's first measure ("price" when there is none), for an example formula."""
    measures = mbql.measures(spec)
    return next(iter(mbql.measure_columns(measures[0])), "price") if measures else "price"


def _calculated_way(ctx: Context, dashboard_id: int, table: JsonDict, formula: str) -> str:
    """What to do with a measure only SQL can calculate, for this user: build it in SQL when they may, else say so.
    Never a different measure quietly built in its place (live re-test: "revenue" became "quantity sold")."""
    if sql_home(ctx, dashboard_id, table["database_id"]) is not None:
        return (
            f"Build it as a new SQL chart instead, now, without asking again: get_schema for the exact table and "
            f"column names, then propose_new_sql_chart with SQL using {formula}."
        )
    return (
        "Tell the user in business words (never naming SQL) that this calculation is not allowed with their data "
        "access, and their admin can allow it. Do NOT build a different measure under their words; you may ASK "
        "whether another chart (for example units sold) would help."
    )


def sql_twin_error(ctx: Context, dashboard_id: int, database_id: int | None, sql: str) -> str | None:
    """The same rule for SQL: an unqualified 'FROM orders' reads the default schema's table; on a dashboard built on
    'kaggle.orders' that is the wrong data set."""
    if database_id is None:
        return None
    found = _tables.tables_in(ctx, database_id)
    for ref in sorted(sqlcheck.table_refs(sql, engine_of(database_id))):
        t = next((x for x in found if x["name"].lower() == ref), None)
        err = _twin_in_use(ctx, dashboard_id, t, sql) if t is not None else None
        if err:
            return err.replace(" instead.", " instead (write the schema in the SQL).")
    return None


def _find_column(
    ctx: Context, dashboard_id: int, column: str | None, table: str | None, among: list[JsonDict] | None = None
) -> JsonDict | str:
    """column_info for a column of the tables the dashboard's charts read, or of `among` (a new dashboard's
    tables), searching every one of them if no table is named."""
    tables = dashboard_table_list(ctx, dashboard_id) if among is None else among
    if table:
        t = _tables.find(tables, table)
        if t is None:
            shown = ", ".join(x["name"] for x in tables) or "none"
            return f"A filter can only use a table the charts read: {shown} (not '{table}')."
        tables = [t]
    for t in tables:
        f = next((f for f in t["fields"] if f["name"].lower() == str(column or "").strip().lower()), None)
        if f is not None:
            return column_info(f, t["table_id"])
    names = sorted({f["name"] for t in tables for f in t["fields"]})
    return f"Unknown column '{column}'. Columns: {', '.join(names)}."


def _filter_column(ctx: Context, dashboard_id: int, prm: JsonDict, column: str | None) -> JsonDict | str:
    """The column a filter means: the one named, else its own slug or name ("city"), else for a date filter
    ("Order Date") the dashboard's only date column. Anything less clear is left to the user."""
    for guess in (column, prm.get("slug"), prm.get("name")):
        if guess:
            col = _find_column(ctx, dashboard_id, guess, None)
            if not isinstance(col, str):
                return col
    if str(prm.get("type") or "").startswith("date") and not column:
        dates = [column_info(f, t["table_id"]) for t in dashboard_table_list(ctx, dashboard_id) for f in t["fields"]]
        dates = [c for c in dates if c["kind"] == "date"]
        if len({c["name"] for c in dates}) == 1:
            return dates[0]
    return _find_column(ctx, dashboard_id, column or prm.get("slug") or prm.get("name"), None)


_FILLER = {
    "the",
    "a",
    "an",
    "of",
    "per",
    "by",
    "and",
    "or",
    "for",
    "in",
    "on",
    "to",
    "with",
    "data",
    "column",
    "columns",
    "field",
    "table",
    "value",
    "values",
    "info",
    "information",
    "number",
    "total",
    "amount",
}


def _data_stems(text: str) -> set[str]:
    """'delivery dates' / 'order_delivered_customer_date' -> {'deliv', 'date', ...}: words cut to 5 letters."""
    words = [w for w in re.findall(r"[a-z0-9]+", str(text or "").lower().replace("_", " ")) if len(w) > 1]
    words = [w for w in words if w not in _FILLER] or words  # "amount" alone is a column's own name
    return {w[:5] if len(w) > 5 else w.rstrip("s") for w in words}


_WHEN = {"date", "time", "times", "datet", "day", "when", "stamp", "on"}  # "purchase date" = order_purchase_timestamp


def _is_when(f: JsonDict) -> bool:
    return any(k in str(f.get(x) or "") for x in ("base_type", "effective_type", "semantic_type")
               for k in ("Date", "Time"))  # fmt: skip


_CHECK_NOTE = (
    "found: the data is there: offer or build the chart (never say it is missing). close: columns that may hold it: "
    "look at them and use one when it fits (never call it missing without saying what you looked at). missing: in no "
    "table the user may use, so no chart (of any kind) can show it: say so plainly in business words and offer what "
    "the data can show instead. Never offer to calculate a missing thing another way."
)


def _judge_columns(ctx: Context, dashboard_id: int, asked: list[str]) -> JsonDict | None:
    """Which real columns hold each thing, judged by the AI from every table and column the user may use (by meaning:
    "revenue" is an amount column, "purchase date" is order_purchase_timestamp), no word lists. Only columns that
    exist are kept. None with no judge or no usable answer."""
    from app.ai import judge

    tables = _tables.table_list(ctx, dashboard_id)
    real: dict[str, tuple[JsonDict, JsonDict]] = {}
    lines = []
    for t in tables:
        fields = t.get("fields") or []
        for f in fields:
            real[f"{t['name']}.{f['name']}".lower()] = (t, f)
        cols = ", ".join(f"{f['name']}" + (f" ({f['display_name']})" if f.get("display_name") else "")
                         + f" [{mbql.kind_of(f)}]" for f in fields)  # fmt: skip
        lines.append(f"{t['name']}: {cols}")
    catalogue = "\n".join(lines)[:12000]
    verdict = judge.ask(ctx, (
        f"The tables and columns the user may use:\n{catalogue}\n\nFor each thing the user needs, which columns "
        f"hold it (by meaning, in any wording)? Things: {json.dumps(asked, ensure_ascii=False)}. Answer "
        '{"found": {"thing": ["table.column", ...]}, "close": {"thing": ["table.column"]}, "missing": ["thing"]}: '
        "found when a column holds it, close when a column may hold it, missing when none does."
    ))  # fmt: skip
    if verdict is None:
        return None

    def shown(key: str) -> str | None:
        hit = real.get(str(key).strip().lower())
        if hit is None:
            return None
        t, f = hit
        return f"{t.get('display_name') or t['name']}: {f.get('display_name') or f['name']} ({t['name']}.{f['name']})"

    found: dict[str, list[str]] = {}
    close: dict[str, list[str]] = {}
    for kind, into in (("found", found), ("close", close)):
        for thing, keys in (verdict.get(kind) or {}).items() if isinstance(verdict.get(kind), dict) else []:
            ok = [x for k in (keys if isinstance(keys, list) else [keys]) if (x := shown(k))]
            if ok and thing in asked and thing not in found:
                into[thing] = ok[:6]
    missing = [t for t in asked if t not in found and t not in close]
    return {"found": found, "close": close, "missing": missing, "note": _CHECK_NOTE}


def check_data(ctx: Context, dashboard_id: int, things: list[Any] | None = None) -> ToolResult:
    """Whether the data the user needs is there, checked against every table and column the user may use (code names,
    Metabase's display names and column types: any schema). Live: "I can't see the delivery dates" (kaggle.orders has
    two), "the purchase date is not available" (order_purchase_timestamp), and "profit using SQL" with no cost data."""
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    asked = [str(t).strip()[:80] for t in (things if isinstance(things, list) else [things]) if str(t or "").strip()]
    if not asked:
        return {"error": 'Give things: the data needed, in plain words (e.g. ["delivery date", "cost"]).'}
    judged = _judge_columns(ctx, dashboard_id, asked[:8])
    if judged is not None:
        return judged
    # no judge (outside a chat) or no answer: the words are matched to column names as written
    cols = [(t, f, _data_stems(f"{f.get('name', '')} {f.get('display_name') or ''}"))
            for t in _tables.table_list(ctx, dashboard_id) for f in t.get("fields") or []]  # fmt: skip
    # a date column also answers for its table: "order date" = the orders table's created_at
    cols = [(t, f, own | _data_stems(_tables.plain_name(t)) if _is_when(f) else own) for t, f, own in cols]

    def shown(t: JsonDict, f: JsonDict) -> str:
        return f"{t.get('display_name') or t['name']}: {f.get('display_name') or f['name']} ({t['name']}.{f['name']})"

    found, close, missing = {}, {}, []
    for thing in asked[:8]:
        want = _data_stems(thing)
        when = bool(want & _WHEN) and bool(want - _WHEN)  # a date of something: any date column with its words
        core = want - _WHEN if when else want
        hits = [shown(t, f) for t, f, own in cols if core and core <= own and (not when or _is_when(f) or want <= own)]
        near = [shown(t, f) for t, f, own in cols if core & own and (not when or _is_when(f))]
        if hits:
            found[thing] = hits[:6]
        elif near:
            close[thing] = near[:6]
        else:
            missing.append(thing)
    return {
        "found": found,
        "close": close,
        "missing": missing,
        "note": _CHECK_NOTE,
    }


def get_tables(ctx: Context, dashboard_id: int, tables: list[Any] | None = None) -> ToolResult:
    """Every table the user may see in Metabase (for new charts and dashboards), with column names and kinds, and
    which of them the dashboard's charts already read (new filters use those)."""
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    found = _tables.table_list(ctx, dashboard_id)
    if not found:
        return {"error": "Metabase shows this user no tables, so nothing new can be built. An admin can give access."}
    out = _tables.listing(found, tables, lambda f: {"name": f["name"], "kind": mbql.kind_of(f)})
    out["on_this_dashboard"] = [t["name"] for t in dashboard_table_list(ctx, dashboard_id)]
    return out


def _save(ctx: Context, dashboard_id: int, **fields: Any) -> ToolResult:
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "chart_id": 0,
        "dashboard_id": dashboard_id,
        "warnings": [],
        "status": "pending",
        **fields,
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


def _owned(ctx: Context, dashboard_id: int | None) -> JsonDict | None:
    return None if dashboard_id is None or dashboard_id not in ctx.dashboard_ids else ctx.dashboard(dashboard_id)


def _edit(ctx: Context, dashboard_id: int, dash: JsonDict, edit: JsonDict, name: str, old: str, new: str) -> ToolResult:
    return _save(
        ctx, dashboard_id, kind="dashboard_edit", field="dashboard", chart_name=name, edit=edit,
        old_sig=structure(dash), old=old, new=new,
    )  # fmt: skip


def _connected(n: int) -> str:
    return f"Connected to {n} chart{'' if n == 1 else 's'}"


def _names(items: list[str]) -> str:
    return ", ".join(items[:6]) + (f" and {len(items) - 6} more" if len(items) > 6 else "")


# ---------------------------------------------------------------- filters
def propose_add_filter(
    ctx: Context, dashboard_id: int | None = None, column: str | None = None, label: str | None = None,
    table: str | None = None, default: str | None = None,
) -> ToolResult:  # fmt: skip
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    col = _find_column(ctx, dashboard_id, column, table)
    if isinstance(col, str):
        return {"error": col}
    said = f"{ctx.said} {ctx.earlier}"
    if ctx.said and not (mentioned(col["name"], said) or mentioned(label, said)):
        return {"error": "The user did not say what to filter by. Do not pick a column: ask them which one."}
    name = (label or "").strip()[:60] or col["name"].replace("_", " ").capitalize()
    if find_param(dash, name) is not None:
        return {"error": f"There is already a filter called {name}. To change its value use propose_filter."}
    value: Any = None
    if default not in (None, ""):
        if col["kind"] == "date":  # the new filter takes any date option (dashboard.PARAM_TYPES)
            value, err = date_default(str(default), None)
            wrong = err or periods.mismatch(ctx.said, periods.read(value), lambda p: f'default "{periods.words(p)}"')
            if wrong:
                return {"error": wrong}
        else:
            value = [str(default)]
    yes, no = linkable(dash, col, why=True)
    if not yes:
        return {
            "error": f"No chart on this dashboard can be filtered by {col['name']}, so the filter would do nothing."
        }
    prm = new_param(name, col, value)
    kind = {"date": "a date filter (any range)", "number": "a number filter", "text": "a list of values"}[col["kind"]]
    out = _edit(
        ctx, dashboard_id, dash, {"type": "add_filter", "param": prm, "column": col}, "New filter",
        f"No {name} filter",
        f'A "{name}" filter ({kind}), connected to {len(yes)} of {len(yes) + len(no)} charts: {_names(yes)}'
        + (f". Default: {default_text({'default': value}) or default}" if value is not None else ""),
    )  # fmt: skip
    if no:
        ctx.proposals[out["proposal_id"]]["warnings"] = [
            f"These charts cannot use this filter and will not change: {'; '.join(no)}."
        ]
        ctx.proposals[out["proposal_id"]]["new"] += f". Not connected: {'; '.join(no)}"
    return out


def propose_connect_filter(
    ctx: Context, dashboard_id: int | None = None, filter_name: str | None = None, column: str | None = None
) -> ToolResult:
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    prm = find_param(dash, filter_name)
    if prm is None:
        names = [p.get("name") for p in dash.get("parameters") or []]
        return {"error": f"No filter called '{filter_name}'. Filters: {', '.join(map(str, names)) or 'none'}."}
    col = _filter_column(ctx, dashboard_id, prm, column)
    if isinstance(col, str):
        return {"error": col + " Say which column this filter should use."}
    linked = {
        dc["id"]
        for dc in dash["dashcards"]
        for pm in dc.get("parameter_mappings") or []
        if pm.get("parameter_id") == prm["id"]
    }
    yes, no = linkable(dash, col, why=True)
    already = [(dc.get("card") or {}).get("name") for dc in dash["dashcards"] if dc["id"] in linked]
    if not yes or len(already) >= len(yes):
        return {"error": "This filter is already connected to every chart that can use it." if yes else
                f"No chart on this dashboard can be filtered by {col['name']}."}  # fmt: skip
    return _edit(
        ctx, dashboard_id, dash, {"type": "connect_filter", "param_id": prm["id"], "column": col}, f"{prm.get('name')} filter",
        _connected(len(already)) + (f": {_names([str(a) for a in already])}" if already else ""),
        f"{_connected(len(yes))}: {_names(yes)}" + (f". Not connected: {'; '.join(no)}" if no else ""),
    )  # fmt: skip


# ---------------------------------------------------------------- tabs and text
# "the same charts on a new tab", "show Revenue on Sales too", "copy these to tab 2": the charts stay where they are
_KEEP_WORDS = re.compile(
    r"\b(same|also|as well|too|cop(y|ies|ied)|duplicate|keep|both|mirror|again|repeat|clone)\b", re.I
)
_KEEP_CLEAR = re.compile(r"\b(same charts?|cop(y|ies|ied)|duplicate|keep (them|the charts?|it)|on both|as well|mirror|clone)\b",
                         re.I)  # fmt: skip
_MOVE_WORDS = re.compile(r"\b(move|moving|moved|shift|transfer|relocate|take .{0,30} off)\b", re.I)


def _tab_intent(ctx: Context) -> str | None:
    """ "keep" (same charts there as well) or "move", from what the user said (a "yes" agrees to the last reply);
    None when it is not clear or outside a chat."""
    reply = ctx.last_reply if agrees_now(ctx) else ""
    # in the assistant's own reply only clear words count: "also" / "too" are everywhere there (live: "You can also
    # tell me what to change" turned a yes to moving charts into "the SAME charts")
    keep = bool(_KEEP_WORDS.search(ctx.said) or _KEEP_CLEAR.search(reply))
    move = bool(_MOVE_WORDS.search(f"{ctx.said} {reply}"))
    return "keep" if keep and not move else "move" if move and not keep else None


def _keep_check(ctx: Context, keep: bool, has_charts: bool) -> str | None:
    """An error when the tool call does the opposite of what the user asked: never move when they said "same"."""
    if not has_charts:
        return None
    wants = _tab_intent(ctx)
    if wants == "keep" and not keep:
        return (
            "The user asked for the SAME charts on the tab, not to move them. Call again with keep_original true: "
            "each chart then shows on both tabs and nothing leaves its tab."
        )
    if wants == "move" and keep:
        return "The user asked to MOVE the charts. Call again with keep_original false (or left out)."
    return None


_OWN_TAB = re.compile(r"\b(own|separate|its own|their own)\s+tab\b|\bon\s+(a|its|one)\s+(new\s+)?tab\b", re.I)
_TWO_NAMES = re.compile(
    r"\b(?:call(?:ed)?|name(?:d)?|tabs?)\s+(?:them\s+|it\s+)?[\"'“]?([\w][\w &/-]{0,38}?)[\"'”]?\s+and\s+"
    r"[\"'“]?([\w][\w &/-]{0,38}?)[\"'”]?\s*(?:$|[.,!?;])",
    re.I,
)


def two_tab_names(said: str) -> tuple[str, str] | None:
    """The two tab names in "call them Cities and Overview" / "two tabs Sales and Costs"."""
    found = _TWO_NAMES.search(said or "")
    return (found.group(1).strip(), found.group(2).strip()) if found else None


def propose_add_tab(
    ctx: Context, dashboard_id: int | None = None, name: str | None = None, chart_ids: list[int] | None = None,
    keep_original: bool = False, first_tab_name: str | None = None,
) -> ToolResult:  # fmt: skip
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    name = str(name or "").strip()[:40]
    if not name:
        return {"error": "The new tab needs a name. Ask the user what to call it."}
    tabs = [t.get("name") for t in dash.get("tabs") or []]
    first = str(first_tab_name or "").strip()[:40] if not tabs else ""
    if not tabs and not first:  # BUG-09: "call them Cities and Overview" -> the first tab is the other name
        pair = two_tab_names(ctx.said)
        if pair and name.lower() in (pair[0].lower(), pair[1].lower()):
            first = pair[1] if pair[0].lower() == name.lower() else pair[0]
    if first and first.lower() == name.lower():
        return {"error": "The first tab and the new tab need different names."}
    if any(str(t).lower() == name.lower() for t in tabs):
        return {
            "error": f"There is already a tab called {name}. To put charts on it use propose_move_to_tab "
            f"(new charts: propose_new_chart with tab {name}); for a new tab pick another name."
        }
    try:
        ids = list(dict.fromkeys(int(c) for c in chart_ids or []))  # a chart given twice moves once
    except (TypeError, ValueError):
        return {"error": "chart_ids must be chart ids (numbers)."}
    if not ids and _OWN_TAB.search(ctx.said or ""):  # "with the segment chart on its own tab" made an empty tab
        from app.ai.tools.layout import charts_named

        wanted = charts_named(dash, ctx.said)
        if wanted:
            return {"error": "The user wants " + ", ".join(f"{n} ({c})" for c, n in wanted) + " on the new tab: "
                             "pass their ids in chart_ids."}  # fmt: skip
    keep = bool(keep_original)
    err = _keep_check(ctx, keep, bool(ids)) or _unasked_moves(ctx, dash, ids, new_tab=True)
    if err:
        return {"error": err}
    moved = []
    for cid in ids:
        dc = dashcard_for_chart(dash, cid)
        if dc is None:
            return {"error": f"Chart {cid} is not on this dashboard."}
        moved.append((dc.get("card") or {}).get("name") or "a chart")
    clash = _moved_already(ctx, dashboard_id, ids, keep)
    if clash:
        return {"error": clash}
    unnamed = [
        n
        for n in (name, first)
        if n and not named_by_user(ctx, n) and not (n == first and n.lower() == FIRST_TAB.lower())
    ]  # the default first tab needs no name given
    if unnamed:
        return {"error": ask_for_names("new tab", unnamed) + (
            "" if tabs else f" The current charts go on a first tab, called {FIRST_TAB} unless the user names it."
        )}  # fmt: skip
    edit: JsonDict = {"type": "add_tab", "name": name, "move_chart_ids": ids}
    if keep and ids:
        edit["keep"] = True
    if not tabs:  # the current charts go on a first tab (as the user named it), never named like the new one
        edit["first_tab"] = first or default_first_tab(name)
    old = "Tabs: " + ", ".join(map(str, tabs)) if tabs else "No tabs"
    left = "all current charts" if keep or not moved else "the other charts"
    new = "Tabs: " + ", ".join(map(str, tabs or [f"{edit['first_tab']} ({left})"])) + f", {name}"
    if not moved:
        new += " (empty)"
    elif keep:
        new += f" (also showing {_names(moved)}; they stay where they are too)"
    else:
        new += f" (with {_names(moved)} moved there)"
    return _edit(ctx, dashboard_id, dash, edit, "New tab", old, new)


_ASKS_MOVE = re.compile(
    r"\b(move|moving|put|place|shift|with|containing|holding|group|split|organi[sz]e|arrange|"
    r"sort|charts?|graphs?|everything|related)\b",
    re.I,
)
_THE_CHART = re.compile(r"\b(?:the|this|that|a|one)\s+(?:[\w&'-]+\s+){0,5}(?:chart|graph)\b(?!s)", re.I)
_SEVERAL = re.compile(r"\b(charts|graphs|all|every|both|these|those|them|everything|related)\b", re.I)


def _new_dashboard_words(said: str) -> bool:
    return bool(re.search(r"\bnew\b.{0,30}\bdashboards?\b", said, re.I)) and not re.search(r"\btabs?\b", said, re.I)


def _unasked_moves(ctx: Context, dash: JsonDict, ids: list[int], new_tab: bool) -> str | None:
    """BUG-126 (live, 523): "add a new tab called Payments" moved 4 payment charts into it, and "move the payment
    mode chart to a payments tab" moved 4. Charts move only when the user asks, and "the ... chart" is one chart.
    A "yes" to a plan is that plan's own moves."""
    said = ctx.said or ""
    # live re-test: "create a new empty dashboard" became a new tab on this one
    if new_tab and wants(ctx, "new_dashboard", lambda: _new_dashboard_words(said)):
        return ("The user asked for a new DASHBOARD, not a tab on this one: use propose_new_dashboard (charts [] when "
                "they asked for an empty one).")  # fmt: skip
    if not ids or not said.strip() or agrees_now(ctx):
        return None

    # this message only: an earlier "move the payment mode chart" in the chat is not this request (live re-test)
    def moves() -> bool:
        return bool(_ASKS_MOVE.search(said) or re.search(r"\btabs\b", said, re.I) or two_tab_names(said))

    if new_tab and not wants(ctx, "moves_charts", moves):
        return ("The user asked only for a new tab, not to move charts into it: add it empty (chart_ids []). You may "
                "offer afterwards to move the charts that fit it.")  # fmt: skip
    if len(ids) > 1 and wants(
        ctx, "one_chart_moved", lambda: bool(_THE_CHART.search(said) and not _SEVERAL.search(said))
    ):
        from app.ai.tools.layout import charts_named

        named = [f"{n} ({c})" for c, n in charts_named(dash, said) if c in ids]
        if len(named) != 1:
            return ("The user asked to move ONE chart, not " + str(len(ids)) + ". Pass only that chart's id"
                    + (f": {named[0]}." if named else "; if it is unclear which one, ask them."))  # fmt: skip
        return f"The user asked to move ONE chart: pass only {named[0]}."
    return None


def _moving_now(ctx: Context, dashboard_id: int) -> dict[int, str]:
    """{chart id: tab} for the charts this turn's earlier changes already move to a tab (not copies)."""
    out: dict[int, str] = {}
    for p in ctx.proposals.values():
        e = p.get("edit") or {}
        if p.get("dashboard_id") not in (None, dashboard_id) or e.get("keep"):
            continue
        if e.get("type") == "add_tab":
            out.update({int(c): str(e.get("name")) for c in e.get("move_chart_ids") or []})
        elif e.get("type") == "move_to_tab":
            out.update({int(c): str(e.get("tab")) for c in e.get("chart_ids") or []})
    return out


def _moved_already(ctx: Context, dashboard_id: int, ids: list[int], keep: bool) -> str | None:
    """Live (dashboard 717): two new tabs in one request both moved all 5 charts; the second won and the first tab
    was left empty. A chart goes to ONE tab per request."""
    if keep:
        return None
    taken = _moving_now(ctx, dashboard_id)
    twice = [f"{c} (already going to {taken[c]})" for c in ids if c in taken]
    if not twice:
        return None
    return ("A chart can go to only one tab: " + ", ".join(twice) + ". Put each chart on the one tab whose topic it "
            "fits; leave these out here.")  # fmt: skip


def _tab_named(dash: JsonDict, name: Any) -> JsonDict | str:
    tabs = dash.get("tabs") or []
    if not tabs:
        return "This dashboard has no tabs."
    found = next((t for t in tabs if str(t.get("name", "")).strip().lower() == str(name or "").strip().lower()), None)
    return found or f"There is no tab called '{name}'. Tabs: {', '.join(str(t.get('name')) for t in tabs)}."


def _on_tab(dash: JsonDict, tab_id: Any) -> list[str]:
    return [
        str((dc.get("card") or {}).get("name"))
        for dc in dash.get("dashcards", [])
        if dc.get("dashboard_tab_id") == tab_id and dc.get("card_id")
    ]


def _charts(n: int) -> str:
    return f"{n} chart{'' if n == 1 else 's'}"


def _tab_line(dash: JsonDict, counts: dict[Any, int] | None = None) -> str:
    counts = counts or {}
    return "Tabs: " + ", ".join(
        f"{t.get('name')} ({_charts(counts.get(t['id'], len(_on_tab(dash, t['id']))))})" for t in dash.get("tabs") or []
    )


def propose_move_to_tab(
    ctx: Context,
    dashboard_id: int | None = None,
    tab: str | None = None,
    chart_ids: list[Any] | None = None,
    from_tab: str | None = None,
    keep_original: bool = False,
) -> ToolResult:
    """Move charts onto a tab that already exists: some charts by id, and/or everything on another tab. With
    keep_original they are shown there as well and stay where they are."""
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    target = _tab_named(dash, tab)
    if isinstance(target, str):
        return {"error": target + " For a new tab use propose_add_tab."}
    keep = bool(keep_original)
    err = _keep_check(ctx, keep, bool(chart_ids or from_tab))
    if err:
        return {"error": err}
    moved, counts = [], {t["id"]: len(_on_tab(dash, t["id"])) for t in dash.get("tabs") or []}
    try:
        ids = list(dict.fromkeys(int(c) for c in chart_ids or []))  # a chart given twice moves (and counts) once
    except (TypeError, ValueError):
        return {"error": "chart_ids must be chart ids (numbers)."}
    clash = _moved_already(ctx, dashboard_id, ids, keep) or _unasked_moves(ctx, dash, ids, new_tab=False)
    if clash:
        return {"error": clash}
    for cid in ids:
        dc = dashcard_for_chart(dash, cid)
        if dc is None:
            return {"error": f"Chart {cid} is not on this dashboard."}
        if dc.get("dashboard_tab_id") != target["id"]:
            moved.append(str((dc.get("card") or {}).get("name")))
            counts[dc.get("dashboard_tab_id")] -= 0 if keep else 1
            counts[target["id"]] += 1
    source_name = None
    if from_tab:
        source = _tab_named(dash, from_tab)
        if isinstance(source, str):
            return {"error": source}
        if source["id"] == target["id"]:
            return {"error": "Those charts are already on that tab."}
        source_name = str(source.get("name"))
        rest = [n for n in _on_tab(dash, source["id"]) if n not in moved]
        moved += rest
        counts[target["id"]] += len(rest) if keep else counts[source["id"]]
        if not keep:
            counts[source["id"]] = 0
    if not moved:
        return {"error": "Nothing to move: those charts are already on that tab (or give chart_ids / from_tab)."}
    edit: JsonDict = {"type": "move_to_tab", "tab": str(target.get("name")), "chart_ids": ids, "from_tab": source_name}
    if keep:
        edit["keep"] = True
    title = f"{'Show on' if keep else 'Move to'} {target.get('name')}"
    out = _edit(ctx, dashboard_id, dash, edit, title, _tab_line(dash), _tab_line(dash, counts))
    ctx.proposals[out["proposal_id"]]["new"] += (
        f" ({_names(moved)} also shown on {target.get('name')}; they stay where they are too)"
        if keep
        else f" ({_names(moved)} moved to {target.get('name')})"
    )
    return out


def propose_remove_tab(
    ctx: Context, dashboard_id: int | None = None, name: str | None = None, move_to: str | None = None
) -> ToolResult:
    """Take a tab off the dashboard. Its charts are never deleted: they move to another tab first."""
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    gone = _tab_named(dash, name)
    if isinstance(gone, str):
        return {"error": gone}
    rest = [t for t in dash.get("tabs") or [] if t is not gone]
    if not rest:
        return {"error": "This is the dashboard's only tab, so it cannot be removed."}
    to = _tab_named(dash, move_to) if move_to else rest[0]
    if isinstance(to, str):
        return {"error": to}
    if to is gone:
        return {"error": "Its charts must move to another tab than the one being removed."}
    charts = _on_tab(dash, gone["id"])
    counts = {t["id"]: len(_on_tab(dash, t["id"])) for t in rest}
    counts[to["id"]] += len(charts)
    after = "Tabs: " + ", ".join(f"{t.get('name')} ({_charts(counts[t['id']])})" for t in rest)
    edit = {"type": "remove_tab", "name": str(gone.get("name")), "move_to": str(to.get("name"))}
    out = _edit(ctx, dashboard_id, dash, edit, f"Remove tab {gone.get('name')}", _tab_line(dash), after)
    if charts:
        ctx.proposals[out["proposal_id"]]["new"] += f" ({_names(charts)} moved to {to.get('name')})"
    ctx.proposals[out["proposal_id"]]["warnings"] = [
        f"The tab {gone.get('name')} is removed; no chart is deleted"
        + (f": its charts move to {to.get('name')}." if charts else ".")
    ]
    return out


def propose_reorder_tabs(ctx: Context, dashboard_id: int | None = None, order: list[Any] | None = None) -> ToolResult:
    """Change the order of the tabs (live, dashboard 717: with no way to do it, the tabs were renamed instead and the
    charts ended up under the wrong names). Names and charts stay as they are."""
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    tabs = sorted(dash.get("tabs") or [], key=lambda t: t.get("position") or 0)
    if len(tabs) < 2:
        return {"error": "This dashboard has fewer than two tabs: there is no order to change."}
    named = []
    for name in order or []:
        found = _tab_named(dash, name)
        if isinstance(found, str):
            return {"error": found}
        if found not in named:
            named.append(found)
    if not named:
        return {"error": "Give the tabs in their new order, by name."}
    named += [t for t in tabs if t not in named]  # tabs not named keep their order, after the named ones
    if [t["id"] for t in named] == [t["id"] for t in tabs]:
        return {"error": "The tabs are already in that order. Tell the user; nothing to change."}
    counts = {t["id"]: len(_on_tab(dash, t["id"])) for t in tabs}

    def line(ts: list[JsonDict]) -> str:
        return "Tabs: " + ", ".join(f"{t.get('name')} ({_charts(counts[t['id']])})" for t in ts)

    edit = {"type": "reorder_tabs", "order": [str(t.get("name")) for t in named]}
    return _edit(ctx, dashboard_id, dash, edit, "Tab order", line(tabs), line(named))


def propose_remove_filter(
    ctx: Context, dashboard_id: int | None = None, filter_names: list[Any] | None = None
) -> ToolResult:
    """Take filters off the dashboard (several at once). Charts stay; they just stop being filtered by them."""
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    params = dash.get("parameters") or []
    if not params:
        return {"error": "This dashboard has no filters."}
    found = []
    for name in filter_names or []:
        prm = find_param(dash, str(name))
        if prm is None:
            return {"error": f"No filter called '{name}'. Filters: {', '.join(str(p.get('name')) for p in params)}."}
        if prm not in found:
            found.append(prm)
    if not found:
        return {"error": "Which filters should be removed?"}
    names = [str(p.get("name")) for p in found]
    left = [str(p.get("name")) for p in params if p not in found]
    out = _edit(
        ctx, dashboard_id, dash, {"type": "remove_filter", "param_ids": [p["id"] for p in found], "names": names},
        "Remove filter" + ("s" if len(found) > 1 else ""), "Filters: " + ", ".join(str(p.get("name")) for p in params),
        "Filters: " + (", ".join(left) or "none"),
    )  # fmt: skip
    ctx.proposals[out["proposal_id"]]["warnings"] = [
        "The charts stay; they will no longer be filtered by " + " or ".join(names) + ". Undo puts the filters back."
    ]
    return out


_RENAME_VERB = re.compile(r"\b(?<!not )(?<!no )(?<!n't )(rename|retitle)\b", re.I)
_TO_NAME = re.compile(r"\b(?:to|as)\s+[\"'“]?([^\"'”,.?!]+?)[\"'”]?\s*(?=$|[,.?!]|\band\b)", re.I)
# live (717): "i asked for arrangement not rename so due to that we have all charts now on finance team tab" gave
# the name "that we have all charts now on finance team tab"
_NOT_A_NAME = re.compile(r"^(that|this|which|it|we|they|you|me|us|them|be|so|do|make|have|see|get)\b", re.I)
_ORDER_WORDS = re.compile(
    r"\b(order|re-?order|arrange(ment)?|rearrange|sequence|swap|first|second|last|before|after|left|right|end)\b", re.I
)
_NAME_WORDS = re.compile(r"\b(re-?name|call(ed)?|name[ds]?|title|label)\b", re.I)


def rename_targets(said: str) -> list[str]:
    """New names the user wrote after "rename ... to" ("rename the state filter to Customer State", "rename Tab 1
    to Sales and Tab 2 to Costs"). A name is short and is not the rest of a sentence."""
    verb = _RENAME_VERB.search(said or "")
    if not verb:
        return []
    found = [t.strip() for t in _TO_NAME.findall(said[verb.end() :])]
    return [t for t in found if t and len(t) <= 40 and len(t.split()) <= 5 and not _NOT_A_NAME.match(t)]


def renames_for_order(said: str, tabs: list[JsonDict], renames: list[JsonDict]) -> bool:
    """Tab renames that only stand in for a new tab order: the user spoke of order, not names, or the new names
    are the same names shuffled."""
    if not renames or any(r["what"] != "tab" for r in renames):
        return False
    shuffled = sorted(str(r["new"]).lower() for r in renames) == sorted(str(r["old"]).lower() for r in renames)
    said_names = any(str(r["new"]).lower() in (said or "").lower() for r in renames)  # "first should be First Tab"
    return shuffled or bool(_ORDER_WORDS.search(said or "") and not _NAME_WORDS.search(said or "") and not said_names)


def propose_rename(ctx: Context, dashboard_id: int | None = None, renames: list[Any] | None = None) -> ToolResult:
    """Rename tabs and/or filters (not charts: those use propose_change). Several in one call."""
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    tabs = sorted(dash.get("tabs") or [], key=lambda t: t.get("position") or 0)
    lists = {"tab": tabs, "filter": dash.get("parameters") or []}
    asked = [{"what": str(r.get("what") or "tab").lower().rstrip("s"), "old": r.get("name"), "new": r.get("new_name")}
             for r in renames or [] if isinstance(r, dict)]  # fmt: skip
    if renames_for_order(ctx.said, tabs, asked):
        return {"error": "The user asked to change the ORDER of the tabs, not their names. Use propose_reorder_tabs "
                         "(the tabs by name, in the new order). Never rename tabs to reorder them: the charts belong "
                         "to the tab, not to its name."}  # fmt: skip
    out: list[JsonDict] = []
    for r in renames or []:
        if not isinstance(r, dict):
            return {"error": 'Each rename must be like {"what": "tab", "name": "Overview", "new_name": "Summary"}.'}
        what = str(r.get("what") or "tab").lower().rstrip("s")
        if what not in lists:
            return {"error": "Only tabs and filters are renamed here. For a chart's title use propose_change."}
        items, key = lists[what], str(r.get("name") or "").strip()
        new = str(r.get("new_name") or "").strip()[: 40 if what == "tab" else 60]
        found = next((x for x in items if str(x.get("name", "")).lower() == key.lower()), None)
        if found is None:  # never by number: "2" could be the 2nd tab or one called "Tab 2"
            order = ("1st", "2nd", "3rd") + tuple(f"{i}th" for i in range(4, 40))
            names = ", ".join(f'"{x.get("name")}" ({order[i]})' for i, x in enumerate(items)) or "none"
            return {"error": f"No {what} called '{key}'. Use the {what}'s exact name; the {what}s are: {names}."}
        if not new:
            return {"error": f'What should the {what} "{found.get("name")}" be called? Ask the user.'}
        targets = rename_targets(ctx.said)
        if (
            any(t.lower() == str(found.get("name")).lower() for t in targets)
            and new.lower() != str(found.get("name")).lower()
        ):
            return {"error": f'The {what} is already called "{found.get("name")}", the name the user asked for. Tell '
                             "them so; nothing needs renaming. Never rename it to something else."}  # fmt: skip
        if targets and new.lower() not in {t.lower() for t in targets}:  # BUG-39: "to Customer State" became "State"
            return {"error": f'The user asked for the name {" or ".join(chr(34) + t + chr(34) for t in targets)}; '
                             f'"{new}" is not it. Use exactly the name they gave.'}  # fmt: skip
        if new.lower() == str(found.get("name")).lower():
            return {"error": f'The {what} is already called "{found.get("name")}". Tell the user; nothing to rename.'}
        if new != found.get("name") and not named_by_user(ctx, new):
            return {"error": ask_for_names(what, [new])}
        if new != found.get("name"):
            out.append({"what": what, "id": found["id"], "old": found.get("name"), "new": new})
    if not out:
        return {"error": "Nothing to rename: say which tab or filter, and its new name."}

    for what, items in lists.items():
        after = {x["id"]: x.get("name") for x in items} | {r["id"]: r["new"] for r in out if r["what"] == what}
        lowered = [str(n).lower() for n in after.values()]
        if len(lowered) != len(set(lowered)):
            return {"error": f"Two {what}s would have the same name. Choose different names."}
    kinds = sorted({r["what"] for r in out})

    def listed(side: str) -> str:  # "Tabs: Tab 1, Tab 2; Filter: City"
        parts = []
        for k in kinds:
            names = [str(r[side]) for r in out if r["what"] == k]
            parts.append(f"{k.capitalize()}{'s' if len(names) > 1 else ''}: {', '.join(names)}")
        return "; ".join(parts)

    old, new = listed("old"), listed("new")
    title = "Rename " + " and ".join(k + "s" if sum(r["what"] == k for r in out) > 1 else k for k in kinds)
    return _edit(ctx, dashboard_id, dash, {"type": "rename", "renames": out}, title, old, new)


def propose_add_text(
    ctx: Context, dashboard_id: int | None = None, text: str | None = None, style: str | None = "heading",
    position: str | None = "top", tab: str | None = None,
) -> ToolResult:  # fmt: skip
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    text = str(text or "").strip()
    style = str(style or "heading").lower()
    position = str(position or "top").lower()
    if not text:
        return {"error": "What should the text say?"}
    if len(text) > MAX_TEXT:
        return {"error": f"Keep the text under {MAX_TEXT} characters."}
    if style not in TEXT_STYLES or position not in ("top", "bottom"):
        return {"error": "style must be heading or text; position must be top or bottom."}
    if ctx.said and _CHANGE_TEXT.search(ctx.said) and not _ADD_WORDS.search(ctx.said) and text_boxes(dash):
        return {
            "error": "The user wants to change or remove a heading or text box that is already there, not add one: "
            "use propose_edit_text or propose_remove_text with its id from TEXT BOXES."
        }
    word = "Heading" if style == "heading" else "Text box"
    where = ""
    if dash.get("tabs"):  # the preview says which tab; an unknown tab is an error, never silently the first one
        found = _tab_named(dash, tab) if tab else (dash.get("tabs") or [])[0]
        if isinstance(found, str):
            return {"error": found}
        tab, where = str(found.get("name")), f' on the "{found.get("name")}" tab'
    else:
        tab = None
    edit = {"type": "add_text", "text": text, "style": style, "position": position, "tab": tab}
    return _edit(
        ctx, dashboard_id, dash, edit, word, "Not there yet", f'{word} "{text[:120]}" at the {position}{where}'
    )


def _boxes_line(boxes: list[JsonDict]) -> str:
    return "; ".join(
        f'{b["id"]}: {b["style"]} "{b["text"][:60]}"' + (f' (tab "{b["tab"]}")' if b["tab"] else "") for b in boxes
    )


def _box(dash: JsonDict, which: Any) -> JsonDict | str:
    """A heading or text box by its id, or by its text (all of it, or a part only one of them has)."""
    boxes = text_boxes(dash)
    if not boxes:
        return "This dashboard has no headings or text boxes."
    key = str(which if which is not None else "").strip()
    if key.isdigit():
        found = next((b for b in boxes if b["id"] == int(key)), None)
    else:
        exact = [b for b in boxes if b["text"].strip().lower() == key.lower()]
        part = [b for b in boxes if key and key.lower() in b["text"].lower()]
        found = exact[0] if len(exact) == 1 else part[0] if len(part) == 1 else None
    if found is None:
        return f"Which one? Use the id. The headings and text boxes are: {_boxes_line(boxes)}."
    return found


_WHICH_BOX = re.compile(r"\b(first|top|second|third|last|bottom|upper|lower|all|every|both|each)\b", re.I)


def _names_box(box: JsonDict, boxes: list[JsonDict], text: str) -> bool:
    """The text names this heading or text box: its words, or a word no other one has ("lakhs", "Q3")."""
    if mentioned(box["text"], text):
        return True

    def distinct(t: str) -> set[str]:  # words of 4+ letters, and anything with a digit (Q3, 2024)
        return {w for w in re.findall(r"[a-z0-9]+", t.lower()) if len(w) >= 4 or re.search(r"\d", w)}

    said = distinct(text)
    others = {w for b in boxes if b is not box for w in distinct(b["text"])}
    own = distinct(box["text"]) - others - {"heading", "text", "note"}
    return bool(own & said)


def _unclear_box(ctx: Context, dash: JsonDict, box: JsonDict) -> str | None:
    """'change the heading' with several headings and none named now or before: ask, never pick one."""
    boxes = text_boxes(dash)
    same_kind = [b for b in boxes if b["style"] == box["style"]] if "heading" in ctx.said.lower() else boxes
    if not ctx.said or len(same_kind) < 2 or _WHICH_BOX.search(ctx.said):
        return None
    if any(_names_box(b, boxes, ctx.said) for b in boxes) or _names_box(box, boxes, ctx.earlier):
        return None
    return f"The user did not say which one they mean. Do not guess: ask them ({_boxes_line(same_kind)})."


def _box_ref(b: JsonDict) -> JsonDict:
    """How a change finds its heading or text box again (on the live dashboard and on the preview copy)."""
    return {"dashcard_id": b["id"], "old_text": b["text"], "tab": b["tab"], "row": b["row"], "col": b["col"]}


def _box_words(b: JsonDict) -> str:
    return (
        ("Heading" if b["style"] == "heading" else "Text box")
        + f' "{b["text"][:120]}"'
        + (f' on the "{b["tab"]}" tab' if b["tab"] else "")
    )


def propose_edit_text(
    ctx: Context, dashboard_id: int | None = None, text_id: Any = None, new_text: str | None = None,
    style: str | None = None,
) -> ToolResult:  # fmt: skip
    """New words for a heading or text box that is already on the dashboard (and/or heading <-> text box)."""
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    box = _box(dash, text_id)
    if isinstance(box, str):
        return {"error": box}
    unclear = _unclear_box(ctx, dash, box)
    if unclear:
        return {"error": unclear}
    text = str(new_text).strip() if new_text is not None else box["text"]
    style = str(style).lower() if style else None
    if not text:
        return {"error": "The new text is empty. To take it off the dashboard use propose_remove_text."}
    if len(text) > MAX_TEXT:
        return {"error": f"Keep the text under {MAX_TEXT} characters."}
    if style is not None and style not in TEXT_STYLES:
        return {"error": "style must be heading or text."}
    if text == box["text"] and style in (None, box["style"]):
        return {"error": "That is what it already says. What should it say instead?"}
    edit = {"type": "edit_text", **_box_ref(box), "text": text, "style": style if style != box["style"] else None}
    after = dict(box, text=text, style=style or box["style"])
    word = "Heading" if box["style"] == "heading" else "Text box"
    return _edit(ctx, dashboard_id, dash, edit, f"Change {word.lower()}", _box_words(box), _box_words(after))


def propose_remove_text(ctx: Context, dashboard_id: int | None = None, text_ids: list[Any] | None = None) -> ToolResult:
    """Take headings or text boxes off the dashboard (charts are never touched)."""
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    if not isinstance(text_ids, list) or not text_ids:
        return {"error": "text_ids must list the ids of the headings or text boxes to remove."}
    boxes: list[JsonDict] = []
    for which in text_ids:
        box = _box(dash, which)
        if isinstance(box, str):
            return {"error": box}
        unclear = _unclear_box(ctx, dash, box)
        if unclear:
            return {"error": unclear}
        if box["id"] not in [b["id"] for b in boxes]:
            boxes.append(box)
    edit = {"type": "remove_text", "boxes": [_box_ref(b) for b in boxes]}
    title = "Remove " + ("text" if len(boxes) == 1 else f"{len(boxes)} headings and text boxes")
    return _edit(ctx, dashboard_id, dash, edit, title, "; ".join(_box_words(b) for b in boxes), "Removed")


def _settings_words(dash: JsonDict, prm: JsonDict) -> str:
    multi = picks_several(dash, prm)
    picks = "" if multi is None else (" | several values" if multi else " | one value")
    return f'{prm.get("name")}: {type_name(prm.get("type"))}{picks} | default: {default_text(prm) or "all values"}'


def propose_filter_settings(
    ctx: Context, dashboard_id: int | None = None, filter_name: str | None = None, multi_select: Any = None,
    filter_type: str | None = None,
) -> ToolResult:  # fmt: skip
    """Let people pick several values (or one) in a filter, and/or change how it matches ("contains", "between")."""
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    prm = find_param(dash, filter_name)
    if prm is None:
        names = ", ".join(str(x.get("name")) for x in dash.get("parameters") or []) or "none"
        return {"error": f"This dashboard has no filter called '{filter_name}'. Its filters: {names}."}
    kind = filter_kind(prm)
    if kind is None:
        return {"error": f"The {prm.get('name')} filter's settings cannot be changed here."}
    if isinstance(multi_select, str):
        multi_select = {"true": True, "yes": True, "false": False, "no": False}.get(multi_select.strip().lower())
    multi = None if multi_select is None else bool(multi_select)
    new_type = None
    if filter_type:
        key = str(filter_type).strip().lower()
        types = FILTER_TYPES[kind]
        new_type = types.get(key) or next((t for t in types.values() if t == key), None)
        if new_type is None:
            other = next((k for k, ts in FILTER_TYPES.items() if key in ts or key in ts.values()), None)
            if other and other != kind:
                return {
                    "error": f"The {prm.get('name')} filter is a {kind} filter (its column holds {kind}s); it cannot "
                    f"become a {other} filter. A filter on another column is a new filter (propose_add_filter)."
                }
            return {"error": f"For a {kind} filter use one of: {', '.join(types)}."}
    after = filter_with(prm, new_type, multi)
    if multi and several_values(after) is None:
        return {
            "error": f'A "{type_name(after.get("type"))}" filter takes one value. Only "is", "is not", "equal to" and '
            '"not equal to" filters can take several values.'
        }
    on_sql, on_variable = filter_links(dash, prm)
    if new_type and new_type != prm.get("type") and on_sql:
        problem, charts = f'match by "{type_name(new_type)}"', on_sql
    elif multi and on_variable:
        problem, charts = "take several values", on_variable
    else:
        problem, charts = "", []
    if problem:
        return {
            "error": f"The {prm.get('name')} filter feeds a value into the SQL of {_names(charts)}: the SQL decides how "
            f"it matches and takes one value, so the filter cannot {problem}. Say so to the user; the chart's SQL "
            "can be changed instead (propose_sql)."
        }
    old, new = _settings_words(dash, prm), _settings_words(dash, after)
    if old == new:
        return {"error": f"Nothing to change: {old}. Say what should be different."}
    edit = {"type": "filter_settings", "param_id": prm["id"], "name": prm.get("name"), "filter_type": new_type,
            "multi": multi}  # fmt: skip
    if default_text(prm) and default_text(after) != default_text(prm):
        new += " (the old default does not fit the new setting)"
    return _edit(ctx, dashboard_id, dash, edit, f"Filter settings: {prm.get('name')}", old, new)


# ---------------------------------------------------------------- new charts and dashboards
_FILTER_WORD = re.compile(r"\bfilters?\b", re.I)
SPLIT_DISPLAYS = ("pie", "bar", "row", "line", "area", "combo", "funnel", "waterfall")


QUERY_KEYS = ("metric", "column", "formula", "label", "group_by", "filters", "sort", "limit", "joins", "more")


def lift_query_keys(args: JsonDict, keep: tuple[str, ...] = ()) -> JsonDict:
    """Parts of a query written next to it ("joins", "limit" beside "query") are moved into it: the model meant
    them for the query. One already inside the query wins; `keep` are the tool's own arguments of that name."""
    loose = {k: args[k] for k in QUERY_KEYS if k in args and k not in keep}
    if not loose:
        return args
    query: JsonDict = args["query"] if isinstance(args.get("query"), dict) else {}
    rest = {k: v for k, v in args.items() if k not in loose}
    return {**rest, "query": {**loose, **query}}


def _tidy_chart(item: JsonDict) -> JsonDict:
    item = lift_query_keys(item)  # live (BUG-62 run): "joins" and "limit" next to the query, not in it
    query = item.get("query")
    if isinstance(query, dict):  # live: the model put "table" inside the query; it belongs to the chart
        item = dict(item, query={k: v for k, v in query.items() if k not in ("table", "title", "display")})
        for k in ("table", "title", "display"):
            if item.get(k) in (None, "") and query.get(k) not in (None, ""):
                item[k] = query[k]
    return item


def _counted(words: str, table: JsonDict | None) -> str:
    """ "Count of rows" said as what is counted: the table's records ("Number of orders"), any schema."""
    things = str((table or {}).get("display_name") or (_tables.plain_name(table) if table else "")).strip().lower()
    return re.sub(r"\bCount of rows\b", f"Number of {things}" if things else "Number of records", words)


def plain_words(words: str, table: JsonDict | None = None) -> str:
    """A checked query's description for a business reader: what it really computes, not what the model said it
    does (live: a quantity × unit price chart offered as "Total quantity by product category"). Columns by their
    Metabase display names; "Count of rows" is the number of the table's records ("Number of orders")."""
    from app.ai import plain

    text = re.sub(r"\b[a-z][a-z0-9_]*\.(?=[a-z])", "", str(words or ""))  # products.category -> category
    text = re.sub(r",?\s*(joining|sorted by)\b.*?(?=,\s*top\b|$)", "", text)  # how, not what
    text = plain.say(_counted(text, table)).strip(" ,")
    return text[:1].upper() + text[1:200]


def offer_charts(ctx: Context, dashboard_id: int | None = None, charts: list[Any] | None = None) -> ToolResult:
    """Charts the assistant wants to SUGGEST, checked against the real tables before the user sees them (live:
    "Monthly New Customers" was offered while no table has a sign-up date). Nothing is built. The app shows the
    ones that can be built as a numbered list; a "yes" then builds exactly those."""
    if _owned(ctx, dashboard_id) is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    if not isinstance(charts, list) or not charts:
        return {"error": "Give charts: a list of {title, display, table, query, explain}."}
    can, cannot = [], []
    for raw in charts[:6]:
        if not isinstance(raw, dict):
            continue
        item = _tidy_chart(raw)
        title = str(item.get("title") or "").strip()[:100]
        if not title:
            continue
        display = str(item.get("display") or "bar").lower()
        if str(item.get("sql") or "").strip():  # a chart only SQL can make: offered in business words, the method
            sql = str(item["sql"]).strip().rstrip(";").strip()  # is the app's business (checked like a build)
            home = (f"Pick a chart type: {', '.join(_NEW_SQL_DISPLAYS)}." if display not in _NEW_SQL_DISPLAYS
                    else _sql_checked(ctx, dashboard_id, sql))  # fmt: skip
            explain = " ".join(str(item.get("explain") or "").split())[:200]
            if isinstance(home, str):
                cannot.append({"title": title, "why": home})
            elif not explain:
                no_explain = "Give explain: one short sentence, in business words, on what the chart shows."
                cannot.append({"title": title, "why": no_explain})
            elif all(o["title"].lower() != title.lower() for o in ctx.offered):
                ctx.offered.append(
                    {
                        "title": title,
                        "display": display,
                        "explain": explain,
                        "spec": {"title": title, "display": display, "sql": sql, "explain": explain},
                    }
                )
                can.append(title)
            continue
        # the same checks as building it (data, and meaning: a calculation the user named is kept whole): what is
        # offered is what a "yes" builds (live: "Sales Value by Product Category" offered as a sum of quantity)
        item = _completed(ctx, dashboard_id, item)  # kept complete: a "yes" builds exactly this
        spec = _chart_spec(ctx, dashboard_id, item)
        if isinstance(spec, str):
            cannot.append({"title": title, "why": spec})
            continue
        shows = plain_words(spec["words"], spec.get("table"))
        data = _offer_data(spec)
        twin = next((o for o in ctx.offered if o["title"].lower() != title.lower() and o.get("data") == data), None)
        if twin:  # BUG-129 (live, 523): two offers showed "Number of customers by Customer City"
            cannot.append({"title": title, "why": f'it shows the same data as "{twin["title"]}" ({shows}); offer a '
                           "chart that shows something different, or drop it"})  # fmt: skip
        elif all(o["title"].lower() != title.lower() for o in ctx.offered):
            ctx.offered.append(
                {
                    "title": title,
                    "display": display,
                    "explain": shows,
                    "data": data,
                    "spec": {k: item[k] for k in ("title", "display", "table", "query") if k in item},
                }
            )
            can.append(title)
    for title, why in _misnamed(ctx, can):  # BUG-129: "Orders by Customer City" counted customers
        can.remove(title)
        ctx.offered[:] = [o for o in ctx.offered if o["title"] != title]
        cannot.append({"title": title, "why": why})
    asked = _asked_count(ctx)
    if asked and len(ctx.offered) > asked:  # spare ones were sent in case some fail: only what was asked for is shown
        ctx.offered[:] = ctx.offered[:asked]
        can = [t for t in can if any(o["title"] == t for o in ctx.offered)]
    short = (f" The user asked for {asked} charts and {len(ctx.offered)} can be offered: offer {asked - len(ctx.offered)} "
             "more now, each showing different data from these (another measure, split or table). If the data "
             "cannot show more, say so in one sentence.") if asked and len(ctx.offered) < asked else ""  # fmt: skip
    return {
        "can_build": can,
        "cannot_build": cannot,
        "note": "The app lists the can_build charts for the user as a numbered list and asks which to add: do not "
        "list them again."
        + (
            " Fix each cannot_build chart now with ONE more offer_charts call (the why says what is missing: the "
            "column to sum or average, a column of another table through joins, a group_by); drop one the data "
            "cannot show."
            if cannot
            else ""
        )
        + short,
    }


def _offer_data(spec: JsonDict) -> str:
    """What an offered chart shows, however many rows it keeps: "top 10 cities" and "top 5 cities" are one idea
    (live, BUG-129 re-test), the lowest ones another."""
    from app.ai.tools.data import _shape

    query = spec["query"]
    lowest = bool(query.get("limit")) and (query.get("sort") or {}).get("direction") == "asc"
    return f"{spec['table_id']}|{'lowest' if lowest else ''}|{_shape(query)}"


def _misnamed(ctx: Context, titles: list[str]) -> list[tuple[str, str]]:
    """[(title, why)] for offered charts whose title says something their data does not show, as the AI reads them
    (one question for the whole offer). No judge: none."""
    from app.ai import judge

    items = [o for o in ctx.offered if o["title"] in titles]
    if not items:
        return []
    listed = "\n".join(f'{i}. "{o["title"]}": shows {o["explain"]}' for i, o in enumerate(items, 1))
    verdict = judge.ask(ctx, (
        f"Charts about to be offered to a business user, each with what its data really shows:\n{listed}\nWhich titles "
        "say something the data does not show (another measure, count or split)? Answer {\"misnamed\": [<numbers>]} "
        "([] when every title fits)."
    ))  # fmt: skip
    got = (verdict or {}).get("misnamed")
    numbers = [n for n in got if isinstance(n, int) and 1 <= n <= len(items)] if isinstance(got, list) else []
    return [(items[n - 1]["title"], f'its title does not say what it shows ({items[n - 1]["explain"]}): give it a '
             "title that does, or drop it") for n in dict.fromkeys(numbers)]  # fmt: skip


def _asked_count(ctx: Context) -> int | None:
    """How many charts the user asked for ("suggest 3 charts"), as the AI reads it, once per message; None when they
    named no number (BUG-131: 3 asked, 2 offered without a word)."""
    from app.ai import judge

    if ctx.asked_count is None and ctx.intent is not None:  # read with the message itself: no call of its own
        read = ctx.intent.number("count")
        ctx.asked_count = read if read is None or 0 <= read <= 12 else 0
    if ctx.asked_count is None:
        verdict = judge.ask(ctx, (
            f'The user wrote: "{ctx.said}". How many charts do they ask for? Answer {{"count": <number>}} or '
            '{"count": null} when they name no number.'
        ))  # fmt: skip
        n = (verdict or {}).get("count")
        ctx.asked_count = n if isinstance(n, int) and 1 <= n <= 12 else 0
    return ctx.asked_count or None


_ANOTHER = re.compile(r"\b(another|second|copy|duplicate|again|separate|extra|one more|also as|version)\b", re.I)


def _already_shown(ctx: Context, dashboard_id: int, t: JsonDict, spec: JsonDict) -> str | None:
    """BUG-128 (live, 523): "Sales by City" offered and "Average Order Value by Month" built while charts with the
    same data were on the dashboard. The same table, measure, split and filters is the same chart."""
    from app.ai.tools.data import _chart_showing

    same = _chart_showing(ctx, dashboard_id, t, spec, exact=True)
    if same is None:
        return None
    return (f'the chart "{same[1]}" on this dashboard already shows this. Point the user to it instead (to see it '
            "another way, change its chart type with propose_change); build a second one only when they ask for "
            "another or a copy.")  # fmt: skip


def _named_number(t: JsonDict, text: Any) -> str | None:
    """The table's one number column whose whole name the text says ("Payment Value by Type": payment_value); None
    when there is none, or more than one ("unit price" wins over the "price" inside it)."""

    def plain(x: Any) -> str:
        return f" {' '.join(re.findall(r'[^\W_]+', str(x or '').lower()))} "

    said = plain(text)
    hits: dict[str, str] = {}
    for f in t.get("fields") or []:
        kind = f"{f.get('base_type') or ''} {f.get('effective_type') or ''}"
        if not re.search(r"Integer|Float|Decimal|Number", kind) or str(f.get("semantic_type")) in (
            "type/PK",
            "type/FK",
        ):
            continue
        for name in (f.get("name"), f.get("display_name")):
            if plain(name).strip() and plain(name) in said:
                hits[str(f["name"])] = max(hits.get(str(f["name"]), ""), plain(name), key=len)
    best = max(hits, key=lambda k: len(hits[k]), default=None)
    return best if best and all(hits[k] in hits[best] for k in hits) else None


def _completed(ctx: Context, dashboard_id: int, item: JsonDict) -> JsonDict:
    """What the model left out but said elsewhere is filled in from the real tables (each cost a whole round live):
    a bare table name two schemas share is the one this dashboard uses, and a sum or average with no column takes
    the number column its own title or explanation names. Anything unclear is left as it is, and refused as before."""
    t = _find_table(ctx, dashboard_id, item.get("table"))
    if isinstance(t, str):
        return item
    query = item.get("query")
    if "." not in str(item.get("table") or "") and _twin_in_use(ctx, dashboard_id, t, json.dumps(query or {})):
        same = [u for u in dashboard_table_list(ctx, dashboard_id)
                if u["database_id"] == t["database_id"] and _tables.plain_name(u) == _tables.plain_name(t)]  # fmt: skip
        if len(same) == 1:
            item, t = dict(item, table=same[0]["name"]), same[0]
    if (
        isinstance(query, dict)
        and query.get("metric") in ("sum", "avg")
        and not (query.get("column") or query.get("formula"))
    ):
        column = _named_number(t, item.get("title")) or _named_number(t, item.get("explain"))
        if column:
            item = dict(item, query=dict(query, column=column))
    return item


def _chart_spec(ctx: Context, dashboard_id: int, item: Any, here: bool = True) -> JsonDict | str:
    """A checked {title, display, database_id, table_id, query} or an error text."""
    if not isinstance(item, dict):
        return "Each chart must be an object with title, display, table and query."
    item = _completed(ctx, dashboard_id, _tidy_chart(item))
    t = _find_table(ctx, dashboard_id, item.get("table"))
    if isinstance(t, str):
        return t
    title = str(item.get("title") or "").strip()[:100]
    if not title:
        return "Each new chart needs a title."
    display = str(item.get("display") or "bar").lower()
    if display not in ALLOWED_DISPLAY:
        return f"Unknown chart type '{display}'. Use one of: {', '.join(ALLOWED_DISPLAY)}."
    if item.get("stacked") not in (None, "", "none", False):
        if display not in ("bar", "area", "row"):
            return f'"{title}": only bar, row and area charts can be stacked, not a {display} chart.'
        item = dict(item, query=dict(item.get("query") or {}, stacked=item["stacked"]))
    twin = _twin_in_use(ctx, dashboard_id, t, json.dumps(item.get("query") or {}))
    if twin:
        return f'"{title}": {twin}'
    try:  # joins: only other tables of the same database that the user may query (same schema first)
        lookup = _tables.lookup(ctx, t["database_id"], t["table_id"])
        spec = mbql.check(item.get("query"), t["fields"], lookup, t["name"])
    except mbql.QueryError as e:
        return f'"{title}": {e}'
    bad = match_values(spec, t["fields"], ctx)
    if bad:
        return f'"{title}": {bad}'
    # `here`: the chart goes on this dashboard (a new dashboard may well hold charts like this one's)
    asked_another = wants(ctx, "another_copy", lambda: bool(_ANOTHER.search(f"{ctx.said} {item.get('explain') or ''}")))
    shown = _already_shown(ctx, dashboard_id, t, spec) if here and not asked_another else None
    if shown:
        return f'"{title}": {shown}'
    wrong = (
        top_n_flip(ctx.said, None, spec, title)
        or missing_measure(ctx, spec, title, [str(c.get("name")) for c in ctx.charts_on(dashboard_id).values()])
        or unpicked_condition(ctx, dashboard_id, t, spec, f"{title} {item.get('explain') or ''}")
        or dropped_part(ctx.said, spec, query_fields(lookup, t["fields"], spec))
        or unasked_formula(ctx.heard(), spec)
        or every_measure_sum(ctx, dashboard_id, t, spec, title)
        or chart_period_error(ctx, spec)
        or date_part_error(title, spec)
    )
    if wrong:
        return f'"{title}": {wrong}'
    if display in SPLIT_DISPLAYS and not spec["group_by"]:  # a pie of one number shows nothing useful
        return (
            f'"{title}": a {display} chart needs something to split by or plot over. Add group_by (for example '
            '[{"column": "status"}]), or use display "scalar" for a single number.'
        )
    return {"title": title, "display": display, "database_id": t["database_id"], "table_id": t["table_id"],
            "query": spec, "words": _counted(mbql.describe(spec), t), "table": t}  # fmt: skip


_REGROUP = re.compile(r"\b(group(s|ed|ing)?|move|moving|moved|organi[sz]e|rearrange|reorgani[sz]e)\b", re.I)
_AT_TOP = re.compile(r"\b(at|to|on)\s+the\s+(very\s+)?top\b|\bfirst\s+row\b|\btop\s+of\s+the\s+dashboard\b", re.I)


def propose_new_chart(
    ctx: Context, dashboard_id: int | None = None, title: str | None = None, display: str | None = None,
    table: str | None = None, query: JsonDict | None = None, explain: str | None = None, tab: str | None = None,
    stacked: str | None = None, position: str | None = None,
) -> ToolResult:  # fmt: skip
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    same = next((dc for dc in dash.get("dashcards") or [] if title and str((dc.get("card") or {}).get("name") or "")
                 .strip().lower() == str(title).strip().lower()), None)  # fmt: skip
    if same is not None and _REGROUP.search(f"{ctx.heard()} {explain or ''}"):  # live: "yes" to 3 tabs rebuilt
        # every chart ("group these charts into tabs"); a new chart of the same name asked for is still built
        return {
            "error": f'"{title}" is already on this dashboard (chart {same["card"]["id"]}): move it, never build it '
            "again. Charts into new tabs: propose_add_tab with chart_ids (one call per new tab, all with "
            "the same first_tab_name for the first group); onto an existing tab: propose_move_to_tab."
        }
    spec = _chart_spec(ctx, dashboard_id, {"title": title, "display": display, "table": table, "query": query,
                                           "stacked": stacked, "explain": explain})  # fmt: skip
    if isinstance(spec, str):
        return {"error": spec}
    tab = str(tab or "").strip()[:100] or None  # may be a tab added earlier in the same message: checked on preview
    where = f' on the "{tab}" tab' if tab else ""
    heard = ctx.heard()
    said_top = bool(_AT_TOP.search(heard)) and not re.search(r"\btop\s+\d", heard)
    noted_top = any(_AT_TOP.search(str(r["value"])) or re.search(r"\btop\b", str(r["value"]), re.I)
                    for k, r in ctx.rules(dashboard_id).items() if k.startswith("note."))  # fmt: skip
    asked = str(position or "").lower()
    # the top only when the user (or a remembered rule) said so: live, a new chart went to the top unasked
    position = "top" if said_top or (asked == "top" and (noted_top or not ctx.said)) else "bottom"
    where += " at the top" if position == "top" else ""
    tabs = dash.get("tabs") or []
    tab_id = next((t["id"] for t in tabs if str(t.get("name", "")).lower() == (tab or "").lower()),
                  tabs[0]["id"] if tabs else None)  # fmt: skip
    look = memory.new_chart_look(ctx.rules(dashboard_id), dash, tab_id, spec["display"])
    remembered = f' ({"; ".join(look["why"])})' if look["why"] else ""
    return _save(
        ctx, dashboard_id, kind="new_chart", field="new_chart", chart_name=spec["title"], new_title=spec["title"],
        new_display=spec["display"], new_query=spec["query"], database_id=spec["database_id"], table_id=spec["table_id"],
        old_sig=signature(dash["dashcards"]), explain=(explain or "").strip()[:300], old="Does not exist yet",
        new=f'A new {spec["display"]} chart "{spec["title"]}"{where}: {spec["words"]}{remembered}', tab_name=tab,
        position=position, look={k: v for k, v in look.items() if k != "why"},
    )  # fmt: skip


_NEW_SQL_DISPLAYS = ("bar", "line", "area", "row", "pie", "table", "scalar", "combo", "scatter", "funnel", "progress")


def _sql_checked(ctx: Context, dashboard_id: int, sql: str) -> int | str:
    """The database a new SQL chart goes to, or why it cannot be made (the same checks for an offer and a build)."""
    if not sql:
        return "Give the complete SQL (one read-only SELECT). Use get_schema for table and column names."
    db = sql_home(ctx, dashboard_id)
    if db is None:
        from app.ai.tools.sql import sql_databases

        dbs = sql_databases(ctx, dashboard_id)
        return _tables.no_sql_message(ctx, dbs[0] if dbs else None)
    from app.ai.tools.sql import sql_rules

    allowed, err = sql_rules(ctx, db)
    err = err or sqlcheck.check(sql, "", allowed, engine_of(db)) or sql_twin_error(ctx, dashboard_id, db, sql)
    if err:
        return err
    if sqlcheck.builder_could_do(sql, engine_of(db)):  # live: a plain sum by payment type was built in SQL
        return (
            "This is a plain one-table chart: build it with propose_new_chart instead (no SQL; it also follows "
            "the dashboard's filters). SQL is only for what the query builder cannot do."
        )
    return db


def propose_new_sql_chart(
    ctx: Context, dashboard_id: int | None = None, title: str | None = None, display: str | None = None,
    sql: str | None = None, explain: str | None = None, tab: str | None = None, position: str | None = None,
) -> ToolResult:  # fmt: skip
    """A brand new chart from its own SQL, for what the query builder cannot do (comparing two columns, date
    differences, a per-order average before a per-category one). Read-only, checked, test-run on preview."""
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    title = " ".join(str(title or "").split())[:100]
    display = str(display or "").strip().lower()
    sql = str(sql or "").strip().rstrip(";").strip()
    if not title:
        return {"error": "The new chart needs a title."}
    if display not in _NEW_SQL_DISPLAYS:
        return {"error": f"Pick a chart type: {', '.join(_NEW_SQL_DISPLAYS)}."}
    db = _sql_checked(ctx, dashboard_id, sql)
    if isinstance(db, str):
        return {"error": db}
    tab = str(tab or "").strip()[:100] or None
    where = f' on the "{tab}" tab' if tab else ""
    position = "top" if str(position or "").lower() == "top" and _AT_TOP.search(ctx.heard()) else "bottom"
    tabs = dash.get("tabs") or []
    tab_id = next((t["id"] for t in tabs if str(t.get("name", "")).lower() == (tab or "").lower()),
                  tabs[0]["id"] if tabs else None)  # fmt: skip
    look = memory.new_chart_look(ctx.rules(dashboard_id), dash, tab_id, display)
    remembered = f' ({"; ".join(look["why"])})' if look["why"] else ""
    explain = (explain or "").strip()[:300]
    return _save(
        ctx, dashboard_id, kind="new_chart", field="new_chart", chart_name=title, new_title=title,
        new_display=display, new_sql=sql, new_query=None, database_id=db, table_id=None,
        old_sig=signature(dash["dashcards"]), explain=explain, old="Does not exist yet",
        new=f'A new {display} chart "{title}"{where}, with its own SQL{": " + explain.rstrip(".") if explain else ""}'
            f"{remembered}",
        tab_name=tab, position=position, look={k: v for k, v in look.items() if k != "why"},
    )  # fmt: skip


def propose_new_dashboard(
    ctx: Context, dashboard_id: int | None = None, name: str | None = None, charts: list[Any] | None = None,
    filters: list[Any] | None = None, heading: str | None = None, tabs: list[Any] | None = None,
) -> ToolResult:  # fmt: skip
    dash = _owned(ctx, dashboard_id)
    if dash is None or dashboard_id is None:
        return {"error": "The user does not have access to that dashboard."}
    name = (name or "").strip()[:100]
    if not name:
        return {"error": "The new dashboard needs a name."}
    charts = charts or []
    empty = wants(ctx, "empty_dashboard", lambda: bool(EMPTY_ASK.search(ctx.said or "")))  # BUG-125
    if empty and charts:
        return {"error": "The user asked for an EMPTY dashboard: call again with charts: [] (no charts). Charts can "
                         "be added afterwards when they ask."}  # fmt: skip
    if not charts and not empty:
        return {"error": "Say which charts the new dashboard should have (at least one). Ask the user if unsure."}
    if len(charts) > MAX_NEW_CHARTS:
        return {"error": f"At most {MAX_NEW_CHARTS} charts at once. More can be added afterwards."}
    specs: list[JsonDict] = []
    for item in charts:
        spec = _chart_spec(ctx, dashboard_id, item, here=False)
        if isinstance(spec, str):
            return {"error": spec}
        twin = next((x for x in specs if (x["table_id"], x["display"], x["words"]) == (spec["table_id"],
                     spec["display"], spec["words"])), None)  # fmt: skip
        if twin:  # QA T35: "Orders by Status" and "Orders by Status 2", the same chart twice
            return {"error": f'"{twin["title"]}" and "{spec["title"]}" are the same chart twice. Each chart must '
                             "show something different; leave out what cannot be built and say so."}  # fmt: skip
        specs.append(spec)
    new_filters = []
    for f in filters or []:
        column = f.get("column") if isinstance(f, dict) else f
        # the charts' tables and the tables they join: a filter on customers.customer_state reaches a chart on
        # orders that joins customers (v3 live: "Unknown column 'customer_state'" on a plan the user approved)
        used = {s["table_id"] for s in specs} | {
            j.get("table_id") for s in specs for j in (s["query"] or {}).get("joins") or []
        }
        among = [t for t in _tables.table_list(ctx, dashboard_id) if t["table_id"] in used]
        col = _find_column(ctx, dashboard_id, column, f.get("table") if isinstance(f, dict) else None, among)
        if isinstance(col, str):
            return {"error": col}
        label = (f.get("label") if isinstance(f, dict) else None) or col["name"].replace("_", " ").capitalize()
        # what the user asked in this request (and the plan a "yes" agreed to); not an earlier, finished request's
        # filters (live: three rejected filter previews became filters on the next new dashboard)
        said = f"{ctx.said} {ctx.thread} {ctx.last_reply if agrees_now(ctx) else ''}"
        if ctx.said and not (_FILTER_WORD.search(said) and (mentioned(col["name"], said) or mentioned(label, said))):
            return {"error": f'The user did not ask for a "{label}" filter (it is not in their request or the plan '
                             "they approved). Leave it out; offer it afterwards if it would help."}  # fmt: skip
        new_filters.append({"name": str(label)[:60], "column": col})
    tab_names = list(dict.fromkeys(str(t).strip()[:40] for t in tabs or [] if str(t).strip()))  # BUG-46
    if len(tab_names) == 1:
        return {"error": "One tab is no tabs: leave tabs out, or give two or more."}
    unnamed = [t for t in tab_names if not named_by_user(ctx, t)]
    if unnamed:
        return {"error": ask_for_names("tab", unnamed)}
    for item, s in zip(charts, specs):
        want = str(item.get("tab") or "").strip() if isinstance(item, dict) else ""
        if tab_names and want and want.lower() not in [t.lower() for t in tab_names]:
            return {
                "error": f'Chart "{s["title"]}" is on tab "{want}", which is not one of tabs: {", ".join(tab_names)}.'
            }
        if tab_names and not want:
            return {"error": f'Say which tab chart "{s["title"]}" goes on ("tab" in each chart).'}
        s["tab"] = want or None
    lines = [f'{s["title"]} ({s["display"]}{", tab " + s["tab"] if s.get("tab") else ""}): {s["words"]}' for s in specs]
    new = (f'A new dashboard "{name}" with {len(specs)} chart{"s" if len(specs) > 1 else ""}: ' + "; ".join(lines)
           if specs else f'A new empty dashboard "{name}" (no charts yet)')  # fmt: skip
    if new_filters:
        new += ". Filters: " + ", ".join(str(f["name"]) for f in new_filters) + " (on every chart they fit, all tabs)"
    if tab_names:
        new += ". Tabs: " + ", ".join(tab_names)
    return _save(
        ctx, dashboard_id, kind="new_dashboard", field="new_dashboard", chart_name="New dashboard", new_title=name,
        new_charts=[{k: s.get(k) for k in ("title", "display", "database_id", "table_id", "query", "tab")} for s in specs],
        new_tabs=tab_names or None, new_filters=new_filters, heading=(heading or "").strip()[:200] or None,
        old="Does not exist yet", new=new,
        look=memory.new_dashboard_look(ctx.rules(None)) or None,  # None: the user's habits only
    )  # fmt: skip


# ---------------------------------------------------------------- what Gemini is told
_QUERY = {
    "type": "object",
    "description": "What the chart shows: metric (count, sum, avg, min, max, distinct, rows), column, group_by "
    "[{column, unit}] (a date's unit: day, week, month, quarter, year, hour, or day-of-week for weekdays, "
    "hour-of-day, month-of-year), filters [{column, op, values, unit}], sort {by, direction}, limit, joins [{table, left, "
    "right}], more [{metric, column, as}] (extra measures in the same chart), formula instead of column for a "
    "calculation (quantity * unit_price). Same shape as get_query. Joins bring in another table's columns (no SQL needed), named "
    "'alias.column' (alias = that table's own name): e.g. table order_items, joins [{table: 'sellers', left: "
    "'seller_id', right: 'seller_id'}], group_by [{column: 'sellers.seller_state'}].",
    "properties": {
        "metric": {"type": "string", "enum": list(mbql.METRICS)},
        "column": {"type": "string", "description": "REQUIRED with sum, avg, min, max and distinct: the column "
                   "measured (e.g. amount). Live: left out in most lookups, costing a round."},
        "formula": {"type": "string", "description": "Instead of column, a calculation of number columns: "
                    "+ - * / and brackets, e.g. \"quantity * unit_price\" (revenue when only a unit price is stored) "
                    "or \"price + freight_value\". With sum, avg, min or max. No SQL needed."},
        "label": {"type": "string", "description": "Name shown for a formula measure, e.g. \"Revenue\"."},
        "group_by": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"column": {"type": "string"}, "unit": {"type": "string"}},
                "required": ["column"],
            },
        },
        "filters": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "column": {"type": "string"}, "op": {"type": "string"},
                    "values": {"type": "array", "items": {"type": "string"}}, "unit": {"type": "string"},
                    "user_wrote": {"type": "string", "description": "Only when the value is the data's name for "
                                   "what the user typed differently (\"Bangalore\" for Bengaluru): their word."},
                },
                "required": ["column", "op"],
            },
        },
        "sort": {"type": "object", "properties": {"by": {"type": "string"}, "direction": {"type": "string"}}},
        "more": {
            "type": "array",
            "description": "More measures in the SAME chart, when the user asks for two or three in one chart "
            "(\"orders and revenue per month\"): [{metric, column, as}]. The first measure is metric/column above. "
            "as = bar, line or area: with display 'combo' each measure is drawn that way (orders as bars, revenue "
            "as a line). Never drop a measure the user asked for, and never title a chart with one it does not build.",
            "items": {
                "type": "object",
                "properties": {"metric": {"type": "string"}, "column": {"type": "string"}, "formula": {"type": "string"},
                               "label": {"type": "string"}, "as": {"type": "string"}},  # fmt: skip
                "required": ["metric"],
            },
        },
        "as": {"type": "string", "description": "With display 'combo': how the first measure is drawn (bar/line/area)."},
        "limit": {"type": "integer"},
        "then_sort": {"type": "string", "enum": ["asc", "desc"], "description": "With sort by the metric and a "
                      "limit: keep that top N and show it in this order (a top 10 shown lowest first)."},
        "joins": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "table": {"type": "string"}, "left": {"type": "string"}, "right": {"type": "string"},
                    "alias": {"type": "string"},
                },
                "required": ["table", "left", "right"],
            },
        },
    },
    "required": ["metric"],
}  # fmt: skip
_DASH = {"type": "integer", "description": "The dashboard (always the open one)."}

DECLARATIONS = [
    {
        "name": "offer_charts",
        "description": "Check charts you want to SUGGEST (nothing is built): each is checked against the tables, and "
        "the app shows the user the ones that can be built. Use it whenever you suggest new charts.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "charts": {
                    "type": "array",
                    "description": "Up to 6 charts: when the user names a number send 2 more than that, else 4, all "
                    "different (the app shows as many as asked for, so one that fails costs nothing). Each {title, "
                    "display, table, query (as for propose_new_chart: a sum or average always names its column), "
                    "explain: one short sentence in business words on what it shows}. A chart the query builder "
                    "cannot make (two columns compared, days between dates): sql (one read-only SELECT, as for "
                    "propose_new_sql_chart) instead of table and query. The user only reads title and explain.",
                    "items": {"type": "object", "properties": {
                        "title": {"type": "string"}, "display": {"type": "string"}, "table": {"type": "string"},
                        "query": _QUERY, "sql": {"type": "string"}, "explain": {"type": "string"}}},  # fmt: skip
                },
            },
            "required": ["dashboard_id", "charts"],
        },
    },
    {
        "name": "check_data",
        "description": "Before telling the user some data is not available, check it here: give the raw data "
        "needed in plain words (\"delivery date\", \"estimated delivery date\", \"cost\"), not a measure made from "
        "it (\"lateness\", \"profit\" = price - cost). found: columns that hold it; missing: in no table the user "
        "may use.",
        "parameters": {
            "type": "object",
            "properties": {"dashboard_id": _DASH,
                           "things": {"type": "array", "items": {"type": "string"}, "description": "Up to 8."}},
            "required": ["dashboard_id", "things"],
        },
    },
    {
        "name": "get_tables",
        "description": "List every table the user may see in Metabase, with column names and kinds (text, number, "
        "date): new charts and dashboards may use any of them, named as listed. on_this_dashboard: the tables the "
        "dashboard's charts already read (a new filter must use one of those). With many tables only names come back: "
        "call again with tables=[...] for their columns.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "tables": {"type": "array", "items": {"type": "string"}, "description": "Only these tables (optional)."},
            },
            "required": ["dashboard_id"],
        },
    },
    {
        "name": "propose_add_filter",
        "description": "Propose a NEW dashboard filter on one column (for example payment_mode, or a date range on created_at). "
        "It is connected to every chart that can use it. To change the value of an EXISTING filter use propose_filter.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "column": {"type": "string", "description": "Column from get_tables."},
                "label": {"type": "string", "description": "Name shown on the filter, e.g. Payment mode."},
                "table": {"type": "string", "description": "Only if several tables have this column."},
                "default": {"type": "string", "description": "Optional starting value. Dates: past7days, thismonth, ..."},
            },
            "required": ["dashboard_id", "column"],
        },
    },
    {
        "name": "propose_connect_filter",
        "description": "Propose connecting an EXISTING filter to the charts it does not filter yet.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "filter_name": {"type": "string"},
                "column": {"type": "string", "description": "Column the filter means, if not the filter's own name."},
            },
            "required": ["dashboard_id", "filter_name"],
        },
    },
    {
        "name": "propose_add_tab",
        "description": (
            "Propose a new tab on the dashboard, optionally with charts on it: moved there, or (keep_original) "
            "the same charts shown there as well. The name comes from the user: if they gave none, ask first (you "
            "may suggest names and wait for a yes)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "name": {"type": "string", "description": "The name the user gave."},
                "first_tab_name": {
                    "type": "string",
                    "description": "Only for a dashboard without tabs: the name the user gave the tab the current "
                    "charts go on (left out: Overview).",
                },
                "chart_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Charts for the new tab (all charts: every chart id).",
                },
                "keep_original": {
                    "type": "boolean",
                    "description": (
                        "true when the user wants the SAME charts on this tab as well (\"same charts\", \"also\", "
                        "\"copy\"): each chart then shows on both tabs, and a later edit to it shows on both. "
                        "false (default): the charts MOVE and leave their tab."
                    ),
                },
            },
            "required": ["dashboard_id", "name"],
        },
    },
    {
        "name": "propose_move_to_tab",
        "description": (
            "Propose moving charts onto a tab that ALREADY exists: some charts (chart_ids), and/or everything on "
            "another tab (from_tab), or with keep_original showing them there as well (they stay where they are). "
            "They go below the charts already there. For a new tab use propose_add_tab."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "tab": {"type": "string", "description": "Name of the tab the charts go to."},
                "chart_ids": {"type": "array", "items": {"type": "integer"}},
                "from_tab": {"type": "string", "description": "Move (or with keep_original, show) everything on this tab."},
                "keep_original": {
                    "type": "boolean",
                    "description": (
                        "true when the user wants the SAME charts on this tab as well (\"same charts\", \"also\", "
                        "\"copy\"): each chart then shows on both tabs, and a later edit to it shows on both. "
                        "false (default): the charts MOVE and leave their tab."
                    ),
                },
            },
            "required": ["dashboard_id", "tab"],
        },
    },
    {
        "name": "propose_reorder_tabs",
        "description": (
            "Propose a new order for the tabs (names and charts stay as they are). Never rename tabs to reorder them."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "order": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The tab names in their new order (tabs left out keep their order, after these).",
                },
            },
            "required": ["dashboard_id", "order"],
        },
    },
    {
        "name": "propose_remove_tab",
        "description": (
            "Propose removing a tab. Its charts are never deleted: they move to move_to (default: the first other "
            "tab) in the same change. 'Move everything from tab 2 to tab 1 and delete tab 2' is ONE call: "
            "name Tab 2, move_to Tab 1."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "name": {"type": "string", "description": "The tab to remove."},
                "move_to": {"type": "string", "description": "The tab its charts move to."},
            },
            "required": ["dashboard_id", "name"],
        },
    },
    {
        "name": "propose_remove_filter",
        "description": "Propose taking one or more filters off the dashboard. The charts stay. Not for charts.",
        "parameters": {
            "type": "object",
            "properties": {"dashboard_id": _DASH, "filter_names": {"type": "array", "items": {"type": "string"}}},
            "required": ["dashboard_id", "filter_names"],
        },
    },
    {
        "name": "propose_rename",
        "description": "Propose new names for tabs and/or filters on the dashboard (several at once). Not for charts.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "renames": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "what": {"type": "string", "description": "tab or filter"},
                            "name": {"type": "string", "description": "Current name, or position (1 = first)."},
                            "new_name": {"type": "string"},
                        },
                        "required": ["what", "name", "new_name"],
                    },
                },
            },
            "required": ["dashboard_id", "renames"],
        },
    },
    {
        "name": "propose_add_text",
        "description": "Propose a heading or a text box (a note) on the dashboard.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "text": {"type": "string"},
                "style": {"type": "string", "enum": list(TEXT_STYLES)},
                "position": {"type": "string", "enum": ["top", "bottom"]},
                "tab": {"type": "string", "description": "Tab name, if the dashboard has tabs."},
            },
            "required": ["dashboard_id", "text"],
        },
    },
    {
        "name": "propose_edit_text",
        "description": "Propose new words for a heading or text box ALREADY on the dashboard (id from TEXT BOXES), "
        "and/or turn a heading into a text box or back. Not for chart titles.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "text_id": {"type": "integer", "description": "The heading's or text box's id."},
                "new_text": {"type": "string", "description": "The complete new text."},
                "style": {"type": "string", "enum": list(TEXT_STYLES)},
            },
            "required": ["dashboard_id", "text_id"],
        },
    },
    {
        "name": "propose_remove_text",
        "description": "Propose taking headings or text boxes off the dashboard. Charts are never removed by this.",
        "parameters": {
            "type": "object",
            "properties": {"dashboard_id": _DASH, "text_ids": {"type": "array", "items": {"type": "integer"}}},
            "required": ["dashboard_id", "text_ids"],
        },
    },
    {
        "name": "propose_filter_settings",
        "description": "Propose a filter's settings: let people pick several values or only one (multi_select), "
        "and/or how it matches (filter_type). Not for its default value (propose_filter) or name (propose_rename).",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "filter_name": {"type": "string"},
                "multi_select": {"type": "boolean", "description": "true: several values; false: one value."},
                "filter_type": {
                    "type": "string",
                    "description": "Text filters: " + ", ".join(FILTER_TYPES["text"]) + ". Number filters: "
                    + ", ".join(FILTER_TYPES["number"]) + ". Date filters: " + ", ".join(FILTER_TYPES["date"]) + ".",
                },
            },
            "required": ["dashboard_id", "filter_name"],
        },
    },
    {
        "name": "propose_new_chart",
        "description": "Propose a brand NEW chart on this dashboard, built from any table in get_tables (no SQL needed). "
        "If the user has not said what it should show, ask first.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "title": {"type": "string"},
                "display": {"type": "string", "description": "bar, line, area, row, pie, table, scalar, ..."},
                "table": {"type": "string"},
                "query": _QUERY,
                "explain": {"type": "string", "description": "One short sentence: what the chart shows."},
                "stacked": {"type": "string", "enum": ["stacked", "100%", "none"],
                            "description": "Bars of two or more series on top of each other (100% = filled)."},
                "position": {"type": "string", "enum": ["top", "bottom"],
                             "description": "top when the user wants it at the top (several: side by side, in the "
                             "order given); default bottom."},
                "tab": {
                    "type": "string",
                    "description": "Name of the tab to put the chart on: an existing tab, or one propose_add_tab adds "
                    "in this same reply. Leave out for the first tab.",
                },
            },
            "required": ["dashboard_id", "title", "display", "table", "query"],
        },
    },
    {
        "name": "propose_new_sql_chart",
        "description": "Propose a brand NEW chart from its own SQL (one read-only SELECT) when the query builder "
        "cannot make it: comparing two columns (delivered later than estimated), date differences (days to "
        "deliver), an average of per-order values, and the like. Use get_schema for exact table and column names "
        "(write them as it shows, e.g. kaggle.orders). First column: what the chart is split by; then the numbers.",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "title": {"type": "string"},
                "display": {"type": "string", "description": "bar, line, area, row, pie, table, scalar, ..."},
                "sql": {"type": "string", "description": "The complete SELECT query."},
                "explain": {"type": "string", "description": "One short sentence, in plain words: what it shows."},
                "position": {"type": "string", "enum": ["top", "bottom"]},
                "tab": {"type": "string", "description": "Name of the tab to put it on. Leave out for the first tab."},
            },
            "required": ["dashboard_id", "title", "display", "sql"],
        },
    },
    {
        "name": "propose_new_dashboard",
        "description": f"Propose a brand NEW dashboard with up to {MAX_NEW_CHARTS} new charts (and optional filters and "
        "heading), built from tables in get_tables. Ask the user what it should show if they have not said. An EMPTY "
        "dashboard when they ask for one: charts [].",
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": _DASH,
                "name": {"type": "string"},
                "charts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"}, "display": {"type": "string"},
                            "table": {"type": "string"}, "query": _QUERY,
                            "tab": {"type": "string", "description": "The tab (one of tabs) it goes on."},
                        },
                        "required": ["title", "display", "table", "query"],
                    },
                },
                "tabs": {"type": "array", "items": {"type": "string"},
                         "description": "Tab names, in order, when the user wants tabs (two or more)."},
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"column": {"type": "string"}, "label": {"type": "string"}},
                        "required": ["column"],
                    },
                },
                "heading": {"type": "string"},
            },
            "required": ["dashboard_id", "name", "charts"],
        },
    },
]  # fmt: skip
