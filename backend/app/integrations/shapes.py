"""What Metabase's data looks like: read and rebuild charts' SQL and dashboards' card lists.
Pure functions (no requests), used by every layer above."""

import copy

from app.core.types import JsonDict

EDIT_KEYS = (
    "id",
    "card_id",
    "row",
    "col",
    "size_x",
    "size_y",
    "parameter_mappings",
    "series",
    "visualization_settings",
    "dashboard_tab_id",
)


TAB_KEYS = ("id", "name", "position", "entity_id")


def clean_tabs(tabs: list[JsonDict] | None) -> list[JsonDict]:
    """Preserve existing dashboard tabs in the shape Metabase expects on PUT /api/dashboard/{id}."""
    out = []
    for tab in tabs or []:
        item = {k: tab[k] for k in TAB_KEYS if k in tab and tab[k] is not None}
        out.append(item)
    return out


def clean_dashcards(dashcards: list[JsonDict]) -> list[JsonDict]:
    """What Metabase needs back when saving a dashboard's cards (drops the nested chart objects)."""
    out = []
    for dc in dashcards:
        item = {k: dc[k] for k in EDIT_KEYS if k in dc}
        for optional in ("series", "dashboard_tab_id"):  # empty values are the default; leaving them out is safer
            if item.get(optional) in (None, []):
                item.pop(optional, None)
        out.append(item)
    return out


def native_sql(card: JsonDict) -> str | None:
    """The SQL text of a chart written in SQL, or None for a query-builder chart.
    Metabase can return the query in the classic shape (dataset_query.native.query) or the newer one (stages)."""
    dq = card.get("dataset_query") or {}
    if dq.get("type") == "native" and isinstance(dq.get("native"), dict):
        return dq["native"].get("query")
    stages = dq.get("stages") or []
    if stages and "native" in str(stages[-1].get("lib/type", "")) and isinstance(stages[-1].get("native"), str):
        return stages[-1]["native"]
    return None


def with_sql(dataset_query: JsonDict, sql: str) -> JsonDict:
    """A copy of a chart's dataset_query with only the SQL text replaced (variables and settings are kept)."""
    dq = copy.deepcopy(dataset_query)
    if dq.get("type") == "native" and isinstance(dq.get("native"), dict):
        dq["native"]["query"] = sql
    else:
        dq["stages"][-1]["native"] = sql
    return dq


def database_of(card: JsonDict) -> int | None:
    dq = card.get("dataset_query") or {}
    return dq.get("database") or card.get("database_id")


def dashcard_for_chart(dash: JsonDict, chart_id: int) -> JsonDict | None:
    return next((dc for dc in dash.get("dashcards", []) if (dc.get("card") or {}).get("id") == chart_id), None)


def template_tags(card: JsonDict) -> list[JsonDict]:
    """The {{variables}} of a SQL chart (classic shape: a dict by name; newer shape: a list)."""
    dq = card.get("dataset_query") or {}
    tags = (dq.get("native") or {}).get("template-tags") if dq.get("type") == "native" else None
    if tags is None and dq.get("stages"):
        tags = dq["stages"][-1].get("template-tags")
    if isinstance(tags, dict):
        return [dict(v, name=v.get("name") or k) for k, v in tags.items()]
    return list(tags or [])


def sql_name(table: JsonDict, default_schema: str | None) -> str:
    """'orders' for a table in the database's default schema (or one without schemas), else 'kaggle.orders'."""
    schema, name = table.get("schema"), str(table.get("name") or "")
    if not schema or (default_schema and str(schema).lower() == str(default_schema).lower()):
        return name
    return f"{schema}.{name}"
