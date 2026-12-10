"""Safety checks for SQL that Gemini writes. Pure functions, no Metabase calls, so they are easy to test.

The rules (all must hold):
  1. one statement, and it is a SELECT (a WITH ... SELECT is fine)
  2. nothing that writes or changes anything (INSERT, UPDATE, DELETE, DROP, ...), no SELECT ... INTO
  3. only tables that are already used on the user's dashboard
  4. no dangerous database functions (pg_sleep, pg_read_file, dblink, ...)
  5. every {{variable}} the chart had is still there, and no new ones (the dashboard filter is wired to them)
A read-only database user is a second lock; these checks are the first.
"""

import re
from typing import Any

MAX_LEN = 5000
MAX_LIMIT = 10000
TAG_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
BAD_FUNCS = re.compile(
    r"^(pg_|lo_|dblink|set_config|current_setting|query_to_xml|xpath|copy|load_file|sleep|benchmark)", re.I
)
DIALECTS = {
    "postgres": "postgres",
    "mysql": "mysql",
    "sqlserver": "tsql",
    "redshift": "redshift",
    "bigquery": "bigquery",
    "snowflake": "snowflake",
    "sqlite": "sqlite",
    "h2": None,
}


def tags_in(sql: str | None) -> set[str]:
    """Names of the {{variables}} in a Metabase SQL query."""
    return set(TAG_RE.findall(sql or ""))


def _parseable(sql: str | None) -> str:
    """Make a Metabase query parseable: drop the [[ ]] optional-clause markers, turn {{x}} into a plain literal."""
    s = (sql or "").replace("[[", " ").replace("]]", " ")
    return TAG_RE.sub("'__tag__'", s)


def _sqlglot() -> tuple[Any, Any]:
    try:
        import sqlglot
        from sqlglot import exp

        return sqlglot, exp
    except ImportError:
        return None, None


def _parse(sql: str, engine: str | None) -> tuple[list[Any] | None, str | None]:
    sqlglot, exp = _sqlglot()
    if sqlglot is None:
        return None, "SQL editing is switched off on this server (the 'sqlglot' package is not installed)."
    dialect = DIALECTS.get(engine, "postgres") if engine else "postgres"
    try:
        trees = [t for t in sqlglot.parse(_parseable(sql), read=dialect) if t is not None]
    except Exception as e:  # sqlglot raises ParseError / TokenError
        return None, f"That SQL could not be read: {str(e).splitlines()[0][:200]}"
    return trees, None


def tables_in(sql: str, engine: str = "postgres") -> set[str]:
    """Lower-case names of the real tables a query reads (CTE names are not tables). Empty set if it cannot be read."""
    trees, err = _parse(sql, engine)
    if err or not trees:
        return set()
    _, exp = _sqlglot()
    found = set()
    for tree in trees:
        ctes = {c.alias.lower() for c in tree.find_all(exp.CTE) if c.alias}
        for t in tree.find_all(exp.Table):
            if t.name and t.name.lower() not in ctes:
                found.add(t.name.lower())
    return found


FORBIDDEN = (
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Create",
    "Alter",
    "Merge",
    "Command",
    "TruncateTable",
    "Into",
    "Set",
    "Grant",
    "Copy",
    "Use",
    "Transaction",
    "Commit",
    "Rollback",
    "LoadData",
    "Lock",
)


def check(new_sql: str, old_sql: str, allowed_tables: set[str], engine: str = "postgres") -> str | None:
    """Return None when the new SQL is safe to preview, otherwise a plain-words error for Gemini / the user."""
    new_sql = (new_sql or "").strip()
    if not new_sql:
        return "The new SQL is empty."
    if len(new_sql) > MAX_LEN:
        return f"The new SQL is too long (more than {MAX_LEN} characters)."
    trees, err = _parse(new_sql, engine)
    if err or trees is None:
        return err
    _, exp = _sqlglot()
    if len(trees) != 1:
        return "Only a single SELECT statement is allowed."
    tree = trees[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Subquery, exp.With)) and tree.find(exp.Select) is None:
        return "Only a SELECT query is allowed."
    if isinstance(tree, (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Alter)):
        return "Only a SELECT query is allowed."
    for name in FORBIDDEN:
        cls = getattr(exp, name, None)
        if cls is not None and tree.find(cls) is not None:
            return "This query would change data or settings. Only read-only SELECT queries are allowed."
    for f in tree.find_all(exp.Func):
        fname = f.sql_name() if hasattr(f, "sql_name") else ""
        if BAD_FUNCS.match(fname or ""):
            return f"The database function {fname} is not allowed."
    for a in tree.find_all(exp.Anonymous):
        if BAD_FUNCS.match(str(a.name or "")):
            return f"The database function {a.name} is not allowed."
    ctes = {c.alias.lower() for c in tree.find_all(exp.CTE) if c.alias}
    allowed = {t.lower() for t in allowed_tables}
    for t in tree.find_all(exp.Table):
        name = (t.name or "").lower()
        if name and name not in ctes and name not in allowed:
            shown = ", ".join(sorted(allowed)) or "none"
            return f"The table '{t.name}' is not used on this dashboard, so it cannot be used here. Allowed tables: {shown}."
    for lim in tree.find_all(exp.Limit):
        try:
            if int(lim.expression.name) > MAX_LIMIT:
                return f"LIMIT is too large (the maximum is {MAX_LIMIT})."
        except (ValueError, AttributeError):
            pass
    old_tags, new_tags = tags_in(old_sql), tags_in(new_sql)
    missing, added = old_tags - new_tags, new_tags - old_tags
    if missing:
        return (
            "The dashboard filter is connected to these variables, so keep them in the SQL: "
            + ", ".join("{{" + t + "}}" for t in sorted(missing))
            + "."
        )
    if added:
        return (
            "New {{variables}} cannot be added ("
            + ", ".join(sorted(added))
            + "). Use only the ones the chart already has."
        )
    return None
