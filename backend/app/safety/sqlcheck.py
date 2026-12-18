"""Safety checks for SQL that Gemini writes. Pure functions, no Metabase calls, so they are easy to test.

The rules (all must hold):
  1. one statement, and it is a SELECT (a WITH ... SELECT is fine)
  2. nothing that writes or changes anything (INSERT, UPDATE, DELETE, DROP, ...), no SELECT ... INTO
  3. only tables the user may see in Metabase (named as SQL names them: orders, kaggle.orders)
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
    r"^(pg_|lo_|dblink|set_config|current_setting|query_to_xml|xpath|copy|load_file|sleep|benchmark|nextval|setval)",
    re.I,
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
    return {t.name.lower() for tree in trees for t in _real_tables(tree, exp)}


def table_refs(sql: str, engine: str = "postgres") -> set[str]:
    """The tables a query reads, as written: 'orders' or 'kaggle.orders' (lower case). Empty if it does not parse."""
    trees, err = _parse(sql, engine)
    if err or not trees:
        return set()
    _, exp = _sqlglot()
    return {(f"{t.db}.{t.name}" if t.db else t.name).lower() for tree in trees for t in _real_tables(tree, exp)}


def _real_tables(tree: Any, exp: Any) -> list[Any]:
    """The table references that are real tables. A name is a CTE only when it is not schema-qualified and is not
    used inside that same CTE's own body ("WITH payroll AS (SELECT * FROM payroll)" reads the real payroll)."""
    ctes = {c.alias.lower() for c in tree.find_all(exp.CTE) if c.alias}
    real = []
    for t in tree.find_all(exp.Table):
        name = (t.name or "").lower()
        if not name:
            continue
        inside, node = set(), t.parent
        while node is not None:  # the CTEs this reference sits in
            if isinstance(node, exp.CTE):
                inside.add((node.alias or "").lower())
            node = node.parent
        if t.db or t.catalog or name not in ctes or name in inside:
            real.append(t)
    return real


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


def builder_could_do(sql: str, engine: str = "postgres") -> bool:
    """A plain one-table query: count / sum / average of a column, grouped, filtered on fixed values, sorted, limited.
    The query builder makes that too (and its charts follow the dashboard's filters; SQL charts do not). Anything
    with a join, a subquery, a calculation, a CASE, a window or two columns compared needs SQL."""
    trees, err = _parse(sql, engine)
    if err or not trees or len(trees) != 1:
        return False
    _, exp = _sqlglot()
    tree = trees[0]
    if not isinstance(tree, exp.Select) or len(list(tree.find_all(exp.Select))) != 1:
        return False  # a subquery, CTE or UNION
    if len(list(tree.find_all(exp.Table))) != 1:
        return False
    for kind in (
        "Join",
        "Case",
        "Window",
        "Add",
        "Sub",
        "Mul",
        "Div",
        "Cast",
        "Extract",
        "DateDiff",
        "DateSub",
        "DateAdd",
        "Coalesce",
        "If",
        "Distinct",
    ):
        cls = getattr(exp, kind, None)
        if cls is not None and tree.find(cls) is not None:
            return False
    for cmp in tree.find_all(exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE):
        if isinstance(cmp.left, exp.Column) and isinstance(cmp.right, exp.Column):
            return False  # two columns compared (delivered later than estimated)
    return True


def check(new_sql: str, old_sql: str, allowed_tables: set[str], engine: str = "postgres") -> str | None:
    """Return None when the new SQL is safe to preview, otherwise a plain-words error for Gemini / the user."""
    new_sql = (new_sql or "").strip()
    if not new_sql:
        return "The new SQL is empty."
    if "/*!" in new_sql or "/*+" in new_sql:  # MySQL runs what is inside these "comments"; hints change execution
        return "Special /*! */ or /*+ */ comments are not allowed."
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
    if not list(_real_tables(tree, exp)):  # "SELECT 1": a placeholder, not a chart's data (live v3 test)
        return "This SQL reads no table, so it shows no data. A chart's SQL must read the tables its numbers come from."
    allowed = {t.lower() for t in allowed_tables}
    for t in _real_tables(tree, exp):
        if t.catalog:
            return f"Name tables as schema.table, without a database in front ({t.sql()})."
        if "." in t.name:  # "kaggle.orders" in quotes is ONE name with a dot in it: the database has no such table
            schema, _, table = t.name.rpartition(".")
            return (
                f'"{t.name}" is quoted as one name, but it is schema {schema} and table {table}: write '
                f'{schema}.{table} (or "{schema}"."{table}"), with nothing in front, and the same for its columns '
                f"({table}.column or an alias)."
            )
        key = f"{t.db}.{t.name}".lower() if t.db else t.name.lower()
        if key not in allowed:
            shown = sorted(allowed)
            more = f" and {len(shown) - 40} more" if len(shown) > 40 else ""
            return (
                f"The table '{key}' is not one this user may see in Metabase, so it cannot be used. "
                f"Tables: {', '.join(shown[:40]) or 'none'}{more}."
            )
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
