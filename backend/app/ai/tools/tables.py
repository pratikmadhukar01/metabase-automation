"""Which database tables the assistant may use: every table the signed-in user may see in Metabase.

Metabase decides, with its own data permissions: the databases and tables are asked from Metabase AS THE USER, so a
table they may not see is never listed, built on or read by SQL. Tables a Metabase admin hid (Table Metadata: hidden,
technical, cruft) are left out as well. SQL is only written where Metabase lets the user write SQL on that database
("native query editing"). Metabase's own demo database is only offered when the dashboard already uses it.

A table is named the way SQL names it: "orders" in the database's default schema (public), "kaggle.orders" in any
other, so two tables called orders in different schemas are never mixed up.
"""

from collections import Counter
from collections.abc import Callable
from typing import Any

from app.ai.tools.context import Context
from app.core.types import JsonDict
from app.integrations import metabase as m
from app.integrations.shapes import database_of

HIDDEN = ("hidden", "technical", "cruft")  # Metabase's visibility types for tables an admin took out of view
MAX_COLUMNS = 400  # more columns than this in one answer: tables are listed by name, columns asked per table


def _cached(ctx: Context, key: tuple[Any, ...], fn: Callable[[], Any]) -> Any:
    if key not in ctx.cache:
        ctx.cache[key] = fn()
    return ctx.cache[key]


def usable(meta: JsonDict) -> list[JsonDict]:
    """The tables in Metabase's answer for one database that are in use and not hidden by an admin."""
    return [
        t
        for t in meta.get("tables") or []
        if str(t.get("visibility_type") or "").lower() not in HIDDEN and t.get("active", True) is not False
    ]


def sql_name(table: JsonDict, default_schema: str | None) -> str:
    """'orders' for a table in the database's default schema (or one without schemas), else 'kaggle.orders'."""
    schema, name = table.get("schema"), str(table.get("name") or "")
    if not schema or (default_schema and str(schema).lower() == str(default_schema).lower()):
        return name
    return f"{schema}.{name}"


def entries(meta: JsonDict, database_id: int, default_schema: str | None) -> list[JsonDict]:
    return [
        {
            "database_id": database_id,
            "table_id": t.get("id"),
            "schema": t.get("schema"),
            "name": sql_name(t, default_schema),
            "fields": t.get("fields") or [],
        }
        for t in usable(meta)
    ]


def databases(ctx: Context) -> dict[int, JsonDict]:
    """{id: database} the user may see in Metabase (its usage-analytics database left out)."""
    return _cached(ctx, ("databases",), lambda: {d["id"]: d for d in m.databases() if not d.get("is_audit")})


def tables_in(ctx: Context, database_id: int) -> list[JsonDict]:
    """The tables of one database the user may see, named for SQL. None at all when Metabase refuses the database."""

    def load() -> list[JsonDict]:
        db = databases(ctx).get(database_id)
        if db is None:
            return []
        try:
            meta = m.db_metadata(database_id)
        except m.MetabaseError:  # no data access to this database
            return []
        return entries(meta, database_id, db.get("default_schema"))

    return _cached(ctx, ("tables", database_id), load)


def used_databases(ctx: Context, dashboard_id: int) -> set[int]:
    return {db for cid in ctx.charts_on(dashboard_id) if (db := database_of(m.get_card(cid))) is not None}


def dashboard_databases(ctx: Context, dashboard_id: int) -> list[int]:
    """The databases offered on this dashboard: the ones its charts use, and every other one the user may see
    (Metabase's demo database only when a chart already uses it)."""
    used = used_databases(ctx, dashboard_id)
    others = {i for i, d in databases(ctx).items() if not d.get("is_sample")}
    return sorted((used | others) & set(databases(ctx)))


def table_list(ctx: Context, dashboard_id: int) -> list[JsonDict]:
    """Every table the user may use here. A name found in two databases gets its database's name in front."""
    out = [t for db in dashboard_databases(ctx, dashboard_id) for t in tables_in(ctx, db)]
    twice = Counter(t["name"].lower() for t in out)
    names = {i: str(d.get("name") or i) for i, d in databases(ctx).items()}
    return [dict(t, name=f"{names[t['database_id']]}: {t['name']}") if twice[t["name"].lower()] > 1 else t for t in out]


def find(tables: list[JsonDict], name: Any) -> JsonDict | None:
    """A table by its name as listed, or by its plain name when only one table has it ('orders' for kaggle.orders
    when no other orders is there)."""
    want = str(name or "").strip().lower()
    exact = [t for t in tables if t["name"].lower() == want]
    if exact:
        return exact[0]
    plain = [t for t in tables if t["name"].lower().split(": ")[-1].split(".")[-1] == want.split(".")[-1]]
    return plain[0] if len(plain) == 1 else None


def sql_allowed(ctx: Context, database_id: int) -> set[str]:
    """The table names SQL may use on this database: 'orders' (default schema) and 'kaggle.orders' forms."""
    out: set[str] = set()
    for t in tables_in(ctx, database_id):
        out.add(t["name"].lower())
        if t["schema"]:
            out.add(f"{t['schema']}.{t['name'].split('.')[-1]}".lower())
    return out


def can_write_sql(ctx: Context, database_id: int | None) -> bool:
    """Whether Metabase lets the user write SQL on this database. Older Metabase versions do not say: then Metabase
    itself checks when the chart is saved."""
    db = databases(ctx).get(database_id) if database_id is not None else None
    if db is None:
        return False
    perm = db.get("native_permissions")
    return perm is None or perm == "write"


def no_sql_message(ctx: Context, database_id: int | None) -> str:
    name = (databases(ctx).get(database_id) or {}).get("name") if database_id is not None else None
    return (
        f"Metabase does not let this user write SQL on {name or 'this database'}, so no SQL can be written or "
        "changed there. Say so; charts built without SQL (propose_new_chart, propose_query) still work."
    )


def listing(tables: list[JsonDict], wanted: list[Any] | None, column: Callable[[JsonDict], JsonDict]) -> JsonDict:
    """What get_tables / get_schema answer: tables with columns, or only their names when that would be too long
    (then the model asks again for the tables it needs)."""
    if wanted:
        picked, unknown = [], []
        for w in wanted:
            t = find(tables, w)
            (picked.append(t) if t else unknown.append(str(w)))
        out: JsonDict = {"tables": [{"table": t["name"], "columns": [column(f) for f in t["fields"]]} for t in picked]}
        if unknown:
            out["unknown"] = unknown
            out["note"] = "Unknown tables. Use names from the list: " + ", ".join(t["name"] for t in tables[:80])
        return out
    if sum(len(t["fields"]) for t in tables) > MAX_COLUMNS:
        return {
            "tables": [{"table": t["name"], "columns": len(t["fields"])} for t in tables],
            "note": "Too many to show every column: call again with tables=[...] for the ones you need.",
        }
    return {"tables": [{"table": t["name"], "columns": [column(f) for f in t["fields"]]} for t in tables]}
