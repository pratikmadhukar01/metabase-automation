"""Which database tables the assistant may use: every table the signed-in user may see in Metabase.

Metabase decides, with its own data permissions: the databases and tables are asked from Metabase AS THE USER, so a
table they may not see is never listed, built on or read by SQL. Tables a Metabase admin hid (Table Metadata: hidden,
technical, cruft) are left out as well. What the user may DO with the data comes from Metabase's permission graph
("Create queries", per database or per schema) and their groups: a table in a schema where none of their groups may
create queries is left out; SQL only where one of their groups has "query builder and native" on the database (or
they are an admin). Metabase's own demo database is only offered when the dashboard already uses it.
Metabase's answers are kept for CACHE_SECONDS per user, so a permission changed in Metabase applies within a minute.

A table is named the way SQL names it: "orders" in the database's default schema (public), "kaggle.orders" in any
other, so two tables called orders in different schemas are never mixed up.
"""

import time
from collections import Counter
from collections.abc import Callable, Hashable
from typing import Any

from app.ai.tools.context import Context
from app.core.types import JsonDict
from app.integrations import metabase as m
from app.integrations.shapes import database_of, sql_name

HIDDEN = ("hidden", "technical", "cruft")  # Metabase's visibility types for tables an admin took out of view
MAX_COLUMNS = 400  # more columns than this in one answer: tables are listed by name, columns asked per table
CACHE_SECONDS = 60  # Metabase's answers (databases, tables, permissions) are reused this long
LEVEL = {"no": 0, "query-builder": 1, "query-builder-and-native": 2}  # Metabase's "Create queries" settings
NO_QUERIES, BUILDER, SQL = 0, 1, 2

_cache: dict[Hashable, tuple[float, Any]] = {}


def _cached(key: tuple[Any, ...], fn: Callable[[], Any]) -> Any:
    """Per user (the key holds their Metabase identity) and only for a short while."""
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    value = fn()
    _cache[key] = (time.time(), value)
    return value


def me() -> JsonDict:
    """The signed-in Metabase user: admin or not, and their groups."""
    return _cached(("me", m.identity()), m.current_user)


def query_level(database_id: int, schema: str | None) -> int:
    """What the user may do with a schema's tables (NO_QUERIES, BUILDER or SQL), from Metabase's permission graph and
    their groups. SQL needs "query builder and native" on the whole database, as in Metabase. When the graph cannot
    be read, what Metabase tells the user about SQL on the database is used."""
    user = me()
    if user.get("is_superuser"):
        return SQL
    graph = _cached(("graph", database_id), lambda: _graph(database_id))
    if graph is None:
        db = databases(None).get(database_id) or {}
        return SQL if db.get("native_permissions") == "write" else BUILDER
    best = NO_QUERIES
    for gid in user.get("group_ids") or []:
        rights = graph.get(int(gid))
        if not rights or rights.get("view-data") == "blocked":
            continue
        value = rights.get("create-queries")
        if isinstance(value, dict):  # per schema: never SQL (Metabase only allows SQL on a whole database)
            value = value.get(schema) if schema is not None else None
            best = max(best, min(BUILDER, LEVEL.get(str(value), NO_QUERIES)))
        else:
            best = max(best, LEVEL.get(str(value), NO_QUERIES))
    return best


def _graph(database_id: int) -> dict[int, JsonDict] | None:
    try:
        return m.query_permissions(database_id)
    except m.MetabaseError:
        return None


def usable(meta: JsonDict) -> list[JsonDict]:
    """The tables in Metabase's answer for one database that are in use and not hidden by an admin."""
    return [
        t
        for t in meta.get("tables") or []
        if str(t.get("visibility_type") or "").lower() not in HIDDEN and t.get("active", True) is not False
    ]


def entries(meta: JsonDict, database_id: int, default_schema: str | None) -> list[JsonDict]:
    return [
        {
            "database_id": database_id,
            "table_id": t.get("id"),
            "schema": t.get("schema"),
            "name": sql_name(t, default_schema),
            "display_name": t.get("display_name"),
            "fields": t.get("fields") or [],
        }
        for t in usable(meta)
    ]


def databases(ctx: Context | None) -> dict[int, JsonDict]:
    """{id: database} the user may see in Metabase (its usage-analytics database left out)."""
    found = _cached(("databases", m.identity()), m.databases)
    return {d["id"]: d for d in found if not d.get("is_audit")}


def tables_in(ctx: Context | None, database_id: int) -> list[JsonDict]:
    """The tables of one database the user may see and query, named for SQL. None at all when Metabase refuses the
    database."""
    db = databases(ctx).get(database_id)
    if db is None:
        return []

    def load() -> JsonDict:
        try:
            return m.db_metadata(database_id)
        except m.MetabaseError:  # no data access to this database
            return {"tables": []}

    meta = _cached(("meta", m.identity(), database_id), load)
    found = entries(meta, database_id, db.get("default_schema"))
    default = db.get("default_schema") or ""  # a table without a schema: Metabase's graph names it ""
    return [t for t in found if query_level(database_id, t["schema"] or default) >= BUILDER]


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


def things(t: JsonDict) -> str:
    """What one row of the table is, in plain words: "orders" (its display name, else its plain name)."""
    return str(t.get("display_name") or plain_name(t)).strip().lower()


def plain_name(t: JsonDict) -> str:
    """'orders' for 'orders', 'kaggle.orders' and 'Analytics DB: kaggle.orders'."""
    return t["name"].lower().split(": ")[-1].split(".")[-1]


def lookup(ctx: Context | None, database_id: int, near: Any = None) -> Callable[[Any], JsonDict | None]:
    """For joins: another table of the same database that the user may query, by name or by id. A bare name that
    two schemas have ('orders' in public and in kaggle) means the one in the schema of `near` (the chart's own
    table, by id): a join never wanders into another data set because its name happens to be the default one."""

    def find_one(key: Any) -> JsonDict | None:
        found = tables_in(ctx, database_id)
        if isinstance(key, int):
            return next((t for t in found if t["table_id"] == key), None)
        base = next((t for t in found if t["table_id"] == near), None) if near is not None else None
        want = str(key or "").strip().lower()
        if base is not None and want and "." not in want:
            same = [t for t in found if plain_name(t) == want and t["schema"] == base["schema"]]
            if len(same) == 1:
                return same[0]
        return find(found, key)

    return find_one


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


def can_write_sql(ctx: Context | None, database_id: int | None) -> bool:
    """Whether Metabase lets the user write SQL on this database (an admin, or a group with "query builder and
    native" on it). Metabase checks this again when the chart is saved."""
    db = databases(ctx).get(database_id) if database_id is not None else None
    if db is None or db.get("native_permissions") == "none":
        return False
    return query_level(database_id, None) >= SQL  # type: ignore[arg-type]


def no_sql_message(ctx: Context, database_id: int | None) -> str:
    name = (databases(ctx).get(database_id) or {}).get("name") if database_id is not None else None
    return (
        f"Metabase does not let this user write SQL on {name or 'this database'} (their data permissions), so no "
        "SQL can be written or changed there. Charts built without SQL (propose_new_chart, propose_query) still work. "
        "When that is not enough, tell the user in business words, never naming SQL: this calculation is not allowed "
        "with their data access, and their admin can allow it."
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
