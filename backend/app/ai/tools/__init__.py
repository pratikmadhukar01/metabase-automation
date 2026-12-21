"""The tools Gemini is allowed to use. All are READ-ONLY or save a proposal; none writes to Metabase.

Gemini sees TOOL_DECLARATIONS. When it asks for a tool, the backend calls run_tool(ctx, name, args).
Ownership is enforced in every tool: a user can only reach charts on dashboards they own.
One file per feature: charts, format, filters, layout, duplicate, sql, query, build.
"""

import inspect
import logging
from collections.abc import Callable

from app.ai.tools import build, charts, data, duplicate, filters, format, layout, query, sql
from app.ai.tools.context import Context, unclear_chart, wrong_kind
from app.core.types import JsonDict, ToolResult
from app.integrations import metabase as m

log = logging.getLogger(__name__)

__all__ = ["Context", "unclear_chart", "wrong_kind", "TOOLS", "TOOL_DECLARATIONS", "run_tool"]

TOOLS: dict[str, Callable[..., ToolResult]] = {
    "list_charts": charts.list_charts,
    "get_chart": charts.get_chart,
    "propose_change": charts.propose_change,
    "get_sql": sql.get_sql,
    "get_schema": sql.get_schema,
    "propose_sql": sql.propose_sql,
    "get_query": query.get_query,
    "propose_query": query.propose_query,
    "get_tables": build.get_tables,
    "propose_add_filter": build.propose_add_filter,
    "propose_connect_filter": build.propose_connect_filter,
    "propose_add_tab": build.propose_add_tab,
    "propose_rename": build.propose_rename,
    "propose_remove_filter": build.propose_remove_filter,
    "propose_add_text": build.propose_add_text,
    "propose_new_chart": build.propose_new_chart,
    "propose_new_dashboard": build.propose_new_dashboard,
    "propose_new_sql_chart": build.propose_new_sql_chart,
    "list_filters": filters.list_filters,
    "propose_filter": filters.propose_filter,
    "propose_layout": layout.propose_layout,
    "propose_arrange": layout.propose_arrange,
    "propose_move_to_tab": build.propose_move_to_tab,
    "propose_remove_tab": build.propose_remove_tab,
    "propose_edit_text": build.propose_edit_text,
    "propose_remove_text": build.propose_remove_text,
    "propose_filter_settings": build.propose_filter_settings,
    "propose_chart_format": format.propose_chart_format,
    "propose_table_columns": format.propose_table_columns,
    "propose_highlight": format.propose_highlight,
    "propose_duplicate_chart": duplicate.propose_duplicate_chart,
    "propose_duplicate_dashboard": duplicate.propose_duplicate_dashboard,
    "offer_charts": build.offer_charts,
    "check_data": build.check_data,
    "propose_reorder_tabs": build.propose_reorder_tabs,
    "get_chart_data": data.get_chart_data,
    "ask_data": data.ask_data,
}

_BY_NAME = {
    d["name"]: d
    for mod in (charts, filters, layout, duplicate, sql, query, build, format, data)
    for d in mod.DECLARATIONS
}
# the order Gemini has always seen them in (changing it changes the prompt); new tools go at the end
TOOL_DECLARATIONS = [
    _BY_NAME[name]
    for name in (
        "list_charts",
        "get_chart",
        "list_filters",
        "propose_filter",
        "propose_layout",
        "propose_duplicate_chart",
        "propose_duplicate_dashboard",
        "get_sql",
        "get_schema",
        "propose_sql",
        "propose_change",
        "get_query",
        "propose_query",
        "get_tables",
        "propose_add_filter",
        "propose_connect_filter",
        "propose_add_tab",
        "propose_rename",
        "propose_remove_filter",
        "propose_add_text",
        "propose_new_chart",
        "propose_new_dashboard",
        "propose_arrange",
        "propose_move_to_tab",
        "propose_remove_tab",
        "propose_edit_text",
        "propose_remove_text",
        "propose_filter_settings",
        "propose_chart_format",
        "propose_table_columns",
        "propose_highlight",
        "offer_charts",
        "propose_new_sql_chart",
        "check_data",
        "propose_reorder_tabs",
        "get_chart_data",
        "ask_data",
    )
]


def run_tool(ctx: Context, name: str, args: JsonDict | None) -> ToolResult:
    """Run a tool Gemini asked for. Unknown names are refused; errors go back to Gemini as text."""
    fn = TOOLS.get(name)
    if fn is None:
        return {"error": f"Unknown tool '{name}'."}
    args = args or {}
    params = inspect.signature(fn).parameters
    if "query" in params and any(k in args and k not in params for k in build.QUERY_KEYS):
        args = build.lift_query_keys(args, tuple(params))  # "joins" beside the query: meant for it
    try:
        return fn(ctx, **args)
    except (TypeError, ValueError, AttributeError) as e:  # the model sent a wrong type (a name for an id, 5 for a text)
        log.warning("tool %s got bad arguments %s: %r", name, list((args or {}).keys()), e)
        return {"error": f"Bad arguments for {name}: {e}. Check each argument's type and try again."}
    except m.MetabaseError as e:
        return {"error": f"Metabase error: {e}"}
