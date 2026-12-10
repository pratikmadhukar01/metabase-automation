"""The tools Gemini is allowed to use. All are READ-ONLY or save a proposal; none writes to Metabase.

Gemini sees TOOL_DECLARATIONS. When it asks for a tool, the backend calls run_tool(ctx, name, args).
Ownership is enforced here: a user can only reach charts on dashboards they own.
"""

import copy
import uuid

from app.integrations import metabase as m
from app.safety import sqlcheck

ALLOWED_FIELDS = ("display", "name", "description")
DATE_VALUES = {
    "today": "thisday",
    "thisday": "thisday",
    "yesterday": "past1days",
    "past7days": "past7days",
    "past30days": "past30days",
    "past90days": "past90days",
    "thisweek": "thisweek",
    "lastweek": "lastweek",
    "thismonth": "thismonth",
    "lastmonth": "lastmonth",
    "thisyear": "thisyear",
    "lastyear": "lastyear",
}
CLEAR_WORDS = {"", "all", "none", "clear", "nothing", "no filter", "remove", "reset"}
LAYOUT_ACTIONS = (
    "move_to_top",
    "move_up",
    "move_down",
    "move_left",
    "move_right",
    "wider",
    "narrower",
    "taller",
    "shorter",
    "full_width",
    "remove",
)
GRID = 24  # Metabase dashboards are 24 columns wide
ALLOWED_DISPLAY = {"bar", "line", "area", "row", "pie", "scatter", "combo", "table", "scalar", "funnel", "waterfall"}

TOOL_DECLARATIONS = [
    {
        "name": "list_charts",
        "description": "List the charts on one of the user's dashboards (id, title, chart type, description).",
        "parameters": {
            "type": "object",
            "properties": {"dashboard_id": {"type": "integer", "description": "The dashboard to look at."}},
            "required": ["dashboard_id"],
        },
    },
    {
        "name": "get_chart",
        "description": "Read one chart's current title, chart type and description.",
        "parameters": {
            "type": "object",
            "properties": {"chart_id": {"type": "integer", "description": "The chart to read."}},
            "required": ["chart_id"],
        },
    },
    {
        "name": "list_filters",
        "description": "List the filters of a dashboard (name, type, current default value, example values).",
        "parameters": {
            "type": "object",
            "properties": {"dashboard_id": {"type": "integer", "description": "The dashboard to look at."}},
            "required": ["dashboard_id"],
        },
    },
    {
        "name": "propose_filter",
        "description": (
            "Propose a new DEFAULT value for one dashboard filter (for example City = Mumbai). Nothing changes until the "
            "user approves. Use list_filters first to find the exact filter name. Use new_value 'all' to clear the filter. "
            "For date filters use one of: " + ", ".join(sorted(DATE_VALUES)) + "."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dashboard_id": {"type": "integer"},
                "filter_name": {"type": "string", "description": "The filter's name as listed by list_filters."},
                "new_value": {"type": "string", "description": "The value to select, or 'all' to clear."},
            },
            "required": ["dashboard_id", "filter_name", "new_value"],
        },
    },
    {
        "name": "propose_layout",
        "description": (
            "Propose ONE layout change for one chart on the open dashboard: move it, resize it, or remove it from this "
            "dashboard (the chart itself is kept). Nothing changes until the user approves. Actions: "
            + ", ".join(LAYOUT_ACTIONS)
            + "."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer"},
                "action": {"type": "string", "enum": list(LAYOUT_ACTIONS)},
            },
            "required": ["chart_id", "action"],
        },
    },
    {
        "name": "propose_duplicate_chart",
        "description": (
            "Propose adding a COPY of an existing chart to the open dashboard, optionally with a new title, "
            "a new chart type and, for a SQL chart, new SQL. This is also how a NEW chart is created: "
            "copy the closest SQL chart and give the copy new SQL and a new title. "
            "Nothing changes until the user approves."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer", "description": "The chart to copy."},
                "new_title": {"type": "string", "description": "Title for the copy (optional)."},
                "new_display": {
                    "type": "string",
                    "description": "Chart type for the copy (optional): " + ", ".join(sorted(ALLOWED_DISPLAY)),
                },
                "new_sql": {
                    "type": "string",
                    "description": (
                        "Optional. Only for a SQL chart: the complete new SQL for the copy, which makes it a NEW "
                        "chart with different data. Same rules as propose_sql (one SELECT, keep the {{variables}}, "
                        "only tables from get_schema)."
                    ),
                },
                "explain": {"type": "string", "description": "One short plain sentence: what the new chart shows."},
                "is_new_chart": {
                    "type": "boolean",
                    "description": (
                        "Set true when the user wants a NEW chart (not just a copy of an existing one). "
                        "A new chart must come with new_sql, so first make sure you know what it should show."
                    ),
                },
            },
            "required": ["chart_id"],
        },
    },
    {
        "name": "propose_duplicate_dashboard",
        "description": (
            "Propose a full copy of the open dashboard as a NEW dashboard (with its own copies of the charts) for the user. "
            "Nothing changes until the user approves."
        ),
        "parameters": {
            "type": "object",
            "properties": {"new_name": {"type": "string", "description": "Name for the new dashboard (optional)."}},
        },
    },
    {
        "name": "get_sql",
        "description": (
            "Read the SQL query behind one chart (only charts written in SQL; "
            "query-builder charts cannot be read this way)."
        ),
        "parameters": {
            "type": "object",
            "properties": {"chart_id": {"type": "integer", "description": "The chart to read."}},
            "required": ["chart_id"],
        },
    },
    {
        "name": "get_schema",
        "description": (
            "List the database tables this dashboard's charts use, with their column names and types (no data). "
            "Only these tables may be used in new SQL."
        ),
        "parameters": {
            "type": "object",
            "properties": {"dashboard_id": {"type": "integer", "description": "The dashboard to look at."}},
            "required": ["dashboard_id"],
        },
    },
    {
        "name": "propose_sql",
        "description": (
            "Propose a NEW SQL query for one SQL chart (for example: top 5 only, a different grouping, an extra column). "
            "Read the current SQL with get_sql and the columns with get_schema first. Write ONE complete SELECT statement, "
            "keep every {{variable}} and [[optional clause]] the chart already has, and use only tables from get_schema. "
            "Nothing changes until the user approves."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer"},
                "new_sql": {"type": "string", "description": "The complete new SQL query."},
                "explain": {
                    "type": "string",
                    "description": "One short plain-language sentence: what the new query does differently.",
                },
            },
            "required": ["chart_id", "new_sql", "explain"],
        },
    },
    {
        "name": "propose_change",
        "description": (
            "Propose ONE change to a chart. This does not change anything: the user must approve it first. "
            "Allowed fields: display (chart type: "
            + ", ".join(sorted(ALLOWED_DISPLAY))
            + "), name (title), description."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_id": {"type": "integer"},
                "field": {"type": "string", "enum": list(ALLOWED_FIELDS)},
                "new_value": {"type": "string", "description": "The new chart type, title or description."},
            },
            "required": ["chart_id", "field", "new_value"],
        },
    },
]


class Context:
    """Per-request state: who the user is, which dashboards they own, proposals made so far."""

    def __init__(self, user_id, dashboard_ids):
        self.user_id = user_id
        self.dashboard_ids = set(dashboard_ids)
        self.proposals = {}
        self._charts = {}  # dashboard_id -> {chart_id: summary}, cached for the request
        self._dash = {}

    def dashboard(self, dashboard_id):
        if dashboard_id not in self._dash:
            self._dash[dashboard_id] = m.get_dashboard(dashboard_id)
        return self._dash[dashboard_id]

    def charts_on(self, dashboard_id):
        if dashboard_id not in self._charts:
            dash = self.dashboard(dashboard_id)
            found = {}
            for dc in dash.get("dashcards", []):
                card = dc.get("card") or {}
                if card.get("id"):  # skip text/heading boxes
                    found[card["id"]] = summary(card)
            self._charts[dashboard_id] = found
        return self._charts[dashboard_id]

    def dashboard_of(self, chart_id):
        for d in sorted(self.dashboard_ids):
            if chart_id in self.charts_on(d):
                return d
        return None

    def owns_chart(self, chart_id):
        return self.dashboard_of(chart_id) is not None


def summary(card):
    return {
        "id": card["id"],
        "name": card.get("name"),
        "display": card.get("display"),
        "description": card.get("description"),
    }


def list_charts(ctx, dashboard_id):
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    return {"dashboard_id": dashboard_id, "charts": list(ctx.charts_on(dashboard_id).values())}


def get_chart(ctx, chart_id):
    if not ctx.owns_chart(chart_id):
        return {"error": "That chart is not on one of the user's dashboards."}
    return summary(m.get_card(chart_id))


def propose_change(ctx, chart_id, field, new_value):
    if not ctx.owns_chart(chart_id):
        return {"error": "That chart is not on one of the user's dashboards."}
    if field not in ALLOWED_FIELDS:
        return {"error": f"Changing '{field}' is not supported yet. Supported: {', '.join(ALLOWED_FIELDS)}."}
    new_value = (new_value or "").strip()
    if field == "display":
        new_value = new_value.lower()
        if new_value not in ALLOWED_DISPLAY:
            return {
                "error": f"'{new_value}' is not a known chart type. Use one of: {', '.join(sorted(ALLOWED_DISPLAY))}."
            }
    if field == "name" and not new_value:
        return {"error": "A chart title cannot be empty."}
    card = m.get_card(chart_id)
    old = card.get(field)
    if old == new_value:
        return {"error": f"The chart's {field} is already '{new_value}'."}
    pid = uuid.uuid4().hex[:8]
    warnings = display_warnings(card, new_value) if field == "display" else []
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "chart_id": chart_id,
        "field": field,
        "warnings": warnings,
        "dashboard_id": ctx.dashboard_of(chart_id),
        "chart_name": card.get("name"),
        "old": old,
        "new": new_value,
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "chart_id": chart_id,
        "field": field,
        "from": old,
        "to": new_value,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


# ---------------------------------------------------------------- layout (positions on the 24-column grid)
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


class LayoutValidationError(ValueError):
    """Raised when a dashboard layout payload has invalid tab references or card geometry."""


def clean_tabs(tabs):
    """Preserve existing dashboard tabs in the shape Metabase expects on PUT /api/dashboard/{id}."""
    out = []
    for tab in tabs or []:
        item = {k: tab[k] for k in TAB_KEYS if k in tab and tab[k] is not None}
        out.append(item)
    return out


def clean_dashcards(dashcards):
    """What Metabase needs back when saving a dashboard's cards (drops the nested chart objects)."""
    out = []
    for dc in dashcards:
        item = {k: dc[k] for k in EDIT_KEYS if k in dc}
        for optional in ("series", "dashboard_tab_id"):  # empty values are the default; leaving them out is safer
            if item.get(optional) in (None, []):
                item.pop(optional, None)
        out.append(item)
    return out


def validate_dashboard_payload(dash, payload):
    """Validate that every card and tab in `payload` is valid for `dash` before calling Metabase."""
    dashboard_id = dash.get("id")
    existing_tabs = dash.get("tabs") or []
    valid_tab_ids = {t["id"] for t in existing_tabs if t.get("id") is not None}

    if "tabs" in payload:
        payload_tabs = payload.get("tabs")
        if payload_tabs is None or not isinstance(payload_tabs, list):
            raise LayoutValidationError(f"Dashboard {dashboard_id} tabs payload must be a list.")
        if not existing_tabs and payload_tabs:
            raise LayoutValidationError(
                f"Dashboard {dashboard_id} has no tabs; cannot send non-empty tabs without creating them first."
            )
        for tab in payload_tabs:
            tid = tab.get("id")
            if tid is None or tid not in valid_tab_ids:
                raise LayoutValidationError(
                    f"Tab {tid} does not belong to dashboard {dashboard_id} (valid tab IDs: {sorted(valid_tab_ids)})."
                )
    elif existing_tabs:
        raise LayoutValidationError(
            f"Dashboard {dashboard_id} has existing tabs {sorted(valid_tab_ids)}; payload must include 'tabs'."
        )

    for dc in payload.get("dashcards", []):
        card_label = dc.get("card_id") if dc.get("card_id") is not None else dc.get("id")
        tab_id = dc.get("dashboard_tab_id")
        if not existing_tabs:
            if tab_id is not None:
                raise LayoutValidationError(
                    f"Card {card_label} references dashboard_tab_id={tab_id}, but dashboard {dashboard_id} has no tabs."
                )
        else:
            if tab_id is None or tab_id not in valid_tab_ids:
                raise LayoutValidationError(
                    f"Card {card_label} references invalid dashboard_tab_id={tab_id} for dashboard {dashboard_id} "
                    f"(valid tab IDs: {sorted(valid_tab_ids)})."
                )
        if dc.get("row", 0) < 0 or dc.get("col", 0) < 0 or dc.get("size_x", 0) < 1 or dc.get("size_y", 0) < 1:
            raise LayoutValidationError(f"Card {card_label} has invalid grid dimensions or position.")
        if dc["col"] + dc["size_x"] > GRID:
            raise LayoutValidationError(f"Card {card_label} exceeds the {GRID}-column grid width.")


def build_dashboard_layout_payload(dash, dashcards):
    """Build and validate a complete PUT /api/dashboard/{id} layout payload preserving tabs and card settings."""
    payload = {
        "dashcards": clean_dashcards(dashcards),
        "tabs": clean_tabs(dash.get("tabs") or []),
    }
    validate_dashboard_payload(dash, payload)
    return payload


def signature(dashcards):
    """Where every card sits. Used to notice that somebody else rearranged the dashboard."""
    return sorted([dc.get("id"), dc["row"], dc["col"], dc["size_x"], dc["size_y"]] for dc in dashcards)


def _overlap(a, b):
    return (
        a["col"] < b["col"] + b["size_x"]
        and b["col"] < a["col"] + a["size_x"]
        and a["row"] < b["row"] + b["size_y"]
        and b["row"] < a["row"] + a["size_y"]
    )


def apply_layout(dashcards, target_id, action):
    """Return the dashboard's cards (clean copies) after one layout action on card `target_id`.
    Other cards on the same tab stay where they are unless the moved card lands on them: then they are pushed down."""
    cards = [dict(dc) for dc in clean_dashcards(dashcards)]
    target = next(dc for dc in cards if dc["id"] == target_id)
    target_tab = target.get("dashboard_tab_id")
    others = [dc for dc in cards if dc is not target]
    if action == "remove":
        return others
    same_tab_others = [o for o in others if o.get("dashboard_tab_id") == target_tab]
    t = target
    if action == "move_to_top":
        t["row"], t["col"] = 0, 0
    elif action in ("move_up", "move_down"):
        if action == "move_up":
            above = [
                o
                for o in same_tab_others
                if o["row"] + o["size_y"] <= t["row"]
                and o["col"] < t["col"] + t["size_x"]
                and t["col"] < o["col"] + o["size_x"]
            ]
            t["row"] = max(above, key=lambda o: o["row"] + o["size_y"])["row"] if above else max(0, t["row"] - 4)
        else:
            below = [
                o
                for o in same_tab_others
                if o["row"] >= t["row"] + t["size_y"]
                and o["col"] < t["col"] + t["size_x"]
                and t["col"] < o["col"] + o["size_x"]
            ]
            t["row"] = min(below, key=lambda o: o["row"])["row"] + 1 if below else t["row"] + 4
    elif action == "move_left":
        t["col"] = max(0, t["col"] - 6)
    elif action == "move_right":
        t["col"] = min(GRID - t["size_x"], t["col"] + 6)
    elif action == "wider":
        t["size_x"] = min(GRID, t["size_x"] + 4)
        t["col"] = min(t["col"], GRID - t["size_x"])
    elif action == "narrower":
        t["size_x"] = max(4, t["size_x"] - 4)
    elif action == "full_width":
        t["col"], t["size_x"] = 0, GRID
    elif action == "taller":
        t["size_y"] += 2
    elif action == "shorter":
        t["size_y"] = max(2, t["size_y"] - 2)
    placed = [t]
    for o in sorted(same_tab_others, key=lambda d: (d["row"], d["col"])):
        moved = True
        while moved:
            moved = False
            for p in placed:
                if _overlap(o, p):
                    o["row"] = p["row"] + p["size_y"]
                    moved = True
        placed.append(o)
    return cards


def position_text(dc):
    if dc is None:
        return "Removed from this dashboard"
    return f"{dc['size_x']} of {GRID} columns wide, {dc['size_y']} rows tall, at column {dc['col'] + 1}, row {dc['row'] + 1}"


def _dashcard_of(dash, chart_id):
    return next((dc for dc in dash.get("dashcards", []) if (dc.get("card") or {}).get("id") == chart_id), None)


def propose_layout(ctx, chart_id, action):
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    if action not in LAYOUT_ACTIONS:
        return {"error": f"Unknown layout action '{action}'. Use one of: {', '.join(LAYOUT_ACTIONS)}."}
    dash = ctx.dashboard(dashboard_id)
    dc = _dashcard_of(dash, chart_id)
    after = apply_layout(dash["dashcards"], dc["id"], action)
    try:
        build_dashboard_layout_payload(dash, after)
    except LayoutValidationError as e:
        return {"error": str(e)}
    new_dc = next((x for x in after if x["id"] == dc["id"]), None)
    old_txt, new_txt = position_text(dc), position_text(new_dc)
    if old_txt == new_txt and signature(after) == signature(dash["dashcards"]):
        return {"error": "That would not change anything (the chart is already there, or at its limit)."}
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "layout",
        "chart_id": chart_id,
        "field": "layout",
        "dashboard_id": dashboard_id,
        "chart_name": (dc.get("card") or {}).get("name"),
        "layout_action": action,
        "old_sig": signature(dash["dashcards"]),
        "old": old_txt,
        "new": new_txt,
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "from": old_txt,
        "to": new_txt,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


def add_dashcard(dashcards, card_id, like=None):
    """The dashboard's cards plus one new card at the bottom (id -1 tells Metabase it is new)."""
    cards = clean_dashcards(dashcards)
    tab_id = (like or {}).get("dashboard_tab_id")
    same_tab = [c for c in cards if c.get("dashboard_tab_id") == tab_id] if tab_id is not None else cards
    bottom = max([c["row"] + c["size_y"] for c in same_tab], default=0)
    sx = min(GRID, (like or {}).get("size_x", 12))
    sy = (like or {}).get("size_y", 6)
    mappings = [
        dict(pm, card_id=card_id) for pm in (like or {}).get("parameter_mappings") or []
    ]  # same filters as the source chart
    new_card = {
        "id": -1,
        "card_id": card_id,
        "row": bottom,
        "col": 0,
        "size_x": sx,
        "size_y": sy,
        "parameter_mappings": mappings,
        "series": [],
        "visualization_settings": {},
    }
    if tab_id is not None:
        new_card["dashboard_tab_id"] = tab_id
    cards.append(new_card)
    return cards


def propose_duplicate_chart(
    ctx, chart_id, new_title=None, new_display=None, new_sql=None, explain=None, is_new_chart=False
):
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    new_display = (new_display or "").strip().lower() or None
    if new_display and new_display not in ALLOWED_DISPLAY:
        return {
            "error": f"'{new_display}' is not a known chart type. Use one of: {', '.join(sorted(ALLOWED_DISPLAY))}."
        }
    card = m.get_card(chart_id)
    title = (new_title or "").strip() or f"Copy of {card.get('name')}"
    display = new_display or card.get("display")
    new_sql = (new_sql or "").strip() or None
    if is_new_chart and not new_sql:
        return {
            "error": (
                "A new chart needs its own data, and the user has not said what it should show. "
                "Do NOT guess. Ask the user ONE short "
                "question: what should the chart show (what to count or add up, grouped by what)? Offer 2 or 3 concrete options "
                "based on the columns from get_schema. Then call this tool again with new_sql."
            )
        }
    if new_sql:
        old = native_sql(card)
        if old is None:
            return {"error": QB_MESSAGE}
        db = database_of(card)
        err = sqlcheck.check(new_sql, old, dashboard_tables(ctx, dashboard_id).get(db, set()), engine_of(db))
        if err:
            return {"error": err}
    dash = ctx.dashboard(dashboard_id)
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "duplicate_chart",
        "chart_id": chart_id,
        "field": "duplicate",
        "dashboard_id": dashboard_id,
        "chart_name": card.get("name"),
        "new_title": title,
        "new_display": display,
        "old_sig": signature(dash["dashcards"]),
        "new_sql": new_sql,
        "explain": (explain or "").strip()[:300],
        "warnings": display_warnings(card, display) if display != card.get("display") and not new_sql else [],
        "old": "Does not exist yet",
        "new": f'A new chart "{title}" ({display}) added at the bottom of the dashboard',
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "to": ctx.proposals[pid]["new"],
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


def propose_duplicate_dashboard(ctx, dashboard_id=None, new_name=None):
    if dashboard_id is None or dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    dash = ctx.dashboard(dashboard_id)
    name = (new_name or "").strip() or f"Copy of {dash.get('name')}"
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "duplicate_dashboard",
        "chart_id": 0,
        "field": "duplicate",
        "dashboard_id": dashboard_id,
        "chart_name": "New dashboard",
        "new_title": name,
        "old": "Does not exist yet",
        "new": f'A new dashboard "{name}": a full copy with its own copies of the charts',
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "to": ctx.proposals[pid]["new"],
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


# ---------------------------------------------------------------- SQL charts
QB_MESSAGE = (
    "This chart is built with the query builder, so its data cannot be edited yet. "
    "Its title, chart type and position can still be changed."
)


def native_sql(card):
    """The SQL text of a chart written in SQL, or None for a query-builder chart.
    Metabase can return the query in the classic shape (dataset_query.native.query) or the newer one (stages)."""
    dq = card.get("dataset_query") or {}
    if dq.get("type") == "native" and isinstance(dq.get("native"), dict):
        return dq["native"].get("query")
    stages = dq.get("stages") or []
    if stages and "native" in str(stages[-1].get("lib/type", "")) and isinstance(stages[-1].get("native"), str):
        return stages[-1]["native"]
    return None


def with_sql(dataset_query, sql):
    """A copy of a chart's dataset_query with only the SQL text replaced (variables and settings are kept)."""
    dq = copy.deepcopy(dataset_query)
    if dq.get("type") == "native" and isinstance(dq.get("native"), dict):
        dq["native"]["query"] = sql
    else:
        dq["stages"][-1]["native"] = sql
    return dq


def database_of(card):
    dq = card.get("dataset_query") or {}
    return dq.get("database") or card.get("database_id")


def engine_of(database_id):
    try:
        return m.get_database(database_id).get("engine") or "postgres"
    except m.MetabaseError:
        return "postgres"


def dashboard_tables(ctx, dashboard_id):
    """{database_id: set of lower-case table names} used by the SQL charts on this dashboard."""
    found = {}
    for cid in ctx.charts_on(dashboard_id):
        card = m.get_card(cid)
        sql, db = native_sql(card), database_of(card)
        if sql and db:
            found.setdefault(db, set()).update(sqlcheck.tables_in(sql, engine_of(db)))
    return found


def get_sql(ctx, chart_id):
    if not ctx.owns_chart(chart_id):
        return {"error": "That chart is not on one of the user's dashboards."}
    card = m.get_card(chart_id)
    sql = native_sql(card)
    if sql is None:
        return {"error": QB_MESSAGE}
    return {"id": chart_id, "name": card.get("name"), "sql": sql, "variables": sorted(sqlcheck.tags_in(sql))}


def get_schema(ctx, dashboard_id):
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    out = []
    for db, names in dashboard_tables(ctx, dashboard_id).items():
        for t in m.db_metadata(db).get("tables", []):
            if (t.get("name") or "").lower() in names:
                out.append(
                    {
                        "table": t["name"],
                        "columns": [
                            {"name": f.get("name"), "type": str(f.get("base_type", "")).replace("type/", "")}
                            for f in t.get("fields", [])
                        ],
                    }
                )
    if not out:
        return {"error": "No SQL charts on this dashboard, so there are no tables to list."}
    return {"dashboard_id": dashboard_id, "tables": out}


def propose_sql(ctx, chart_id, new_sql, explain=None):
    dashboard_id = ctx.dashboard_of(chart_id)
    if dashboard_id is None:
        return {"error": "That chart is not on one of the user's dashboards."}
    card = m.get_card(chart_id)
    old = native_sql(card)
    if old is None:
        return {"error": QB_MESSAGE}
    new_sql = (new_sql or "").strip()
    if new_sql == old.strip():
        return {"error": "That is the same SQL the chart already has."}
    db = database_of(card)
    err = sqlcheck.check(new_sql, old, dashboard_tables(ctx, dashboard_id).get(db, set()), engine_of(db))
    if err:
        return {"error": err}
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "sql",
        "chart_id": chart_id,
        "field": "sql",
        "dashboard_id": dashboard_id,
        "chart_name": card.get("name"),
        "old": old,
        "new": new_sql,
        "explain": (explain or "").strip()[:300],
        "warnings": [],
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


# ---------------------------------------------------------------- warnings for chart types that do not fit
def _kind(col):
    t = str(col.get("effective_type") or col.get("base_type") or "")
    if any(x in t for x in ("Date", "Time")):
        return "time"
    if any(x in t for x in ("Integer", "Float", "Decimal", "Number")):
        return "number"
    return "text"


def display_warnings(card, display):
    """Plain-words warnings when a chart type is unlikely to suit the chart's columns. Empty list = looks fine."""
    meta = card.get("result_metadata") or []
    if not meta or display == "table":
        return []
    kinds = [_kind(c) for c in meta]
    out = []
    if display == "scalar":
        if len(meta) > 1:
            out.append(
                f"A number tile shows a single value, but this chart has {len(meta)} columns. Only the first value would show."
            )
        return out
    if len(meta) < 2:
        return [f"A {display} chart needs at least two columns (a category and a number). This chart has {len(meta)}."]
    if display == "scatter":
        if kinds.count("number") < 2:
            out.append("A scatter chart needs two numeric columns, and this chart has fewer.")
        return out
    if "number" not in kinds:
        out.append("This chart has no numeric column, so a {} chart will have nothing to measure.".format(display))
    if display in ("line", "area") and kinds[0] == "text":
        out.append(
            "A line joins points in order. Over text categories (not dates or numbers) it can mislead, "
            "and a bar chart may read better."
        )
    if display in ("funnel", "waterfall") and kinds[0] != "text":
        out.append(f"A {display} chart works best with steps or categories in the first column.")
    if display == "pie":
        n = m.card_row_count(card["id"])
        if n is not None and n > 8:
            out.append(f"A pie chart with {n} slices is hard to read. A bar chart may work better.")
    return out


# ---------------------------------------------------------------- dashboard filters
def default_text(param):
    """A filter's default value as plain text; None means 'no default' (all values)."""
    d = param.get("default")
    if d is None or d == [] or d == "":
        return None
    return ", ".join(str(x) for x in d) if isinstance(d, list) else str(d)


def is_date(param):
    return str(param.get("type", "")).startswith("date/")


def is_number(param):
    return str(param.get("type", "")).startswith("number/")


def find_param(dash, name):
    name = (name or "").strip().lower()
    for p in dash.get("parameters", []):
        if name in (str(p.get("name", "")).lower(), str(p.get("id", "")).lower(), str(p.get("slug", "")).lower()):
            return p
    return None


def build_default(dashboard_id, param, new_value):
    """Turn what the user said into the value Metabase stores. Returns (default, error); default None = clear."""
    value = (new_value or "").strip()
    if value.lower() in CLEAR_WORDS:
        return None, None
    if is_date(param):
        key = value.lower().replace(" ", "").replace("_", "").replace("-", "")
        if key not in DATE_VALUES:
            return None, f"For a date filter use one of: {', '.join(sorted(DATE_VALUES))}."
        return DATE_VALUES[key], None
    if is_number(param):
        try:
            num = float(value)
        except ValueError:
            return None, f"'{value}' is not a number."
        return [int(num) if num.is_integer() else num], None
    known = m.param_values(dashboard_id, param["id"])
    if known:
        match = next((k for k in known if k.lower() == value.lower()), None)
        if match is None:
            return (
                None,
                f"'{value}' is not a value of the {param.get('name')} filter. Some values: {', '.join(known[:15])}.",
            )
        value = match
    return [value], None


def list_filters(ctx, dashboard_id):
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    out = []
    for p in ctx.dashboard(dashboard_id).get("parameters", []):
        item = {"name": p.get("name"), "type": p.get("type"), "current_default": default_text(p) or "all values"}
        if not is_date(p) and not is_number(p):
            vals = m.param_values(dashboard_id, p["id"])
            if vals:
                item["example_values"] = vals[:15]
        out.append(item)
    return {"dashboard_id": dashboard_id, "filters": out}


def propose_filter(ctx, dashboard_id, filter_name, new_value):
    if dashboard_id not in ctx.dashboard_ids:
        return {"error": "The user does not have access to that dashboard."}
    dash = ctx.dashboard(dashboard_id)
    param = find_param(dash, filter_name)
    if param is None:
        names = ", ".join(str(p.get("name")) for p in dash.get("parameters", [])) or "none"
        return {"error": f"This dashboard has no filter called '{filter_name}'. Its filters: {names}."}
    default, err = build_default(dashboard_id, param, new_value)
    if err:
        return {"error": err}
    old = default_text(param)
    new = default_text({"default": default})
    if old == new:
        return {"error": f"The {param.get('name')} filter is already set to {new or 'all values'}."}
    pid = uuid.uuid4().hex[:8]
    ctx.proposals[pid] = {
        "id": pid,
        "user_id": ctx.user_id,
        "kind": "filter",
        "chart_id": 0,
        "field": "filter",
        "param_id": param["id"],
        "dashboard_id": dashboard_id,
        "chart_name": f"{param.get('name')} filter",
        "old": old or "All values",
        "new": new or "All values",
        "new_default": default,
        "status": "pending",
    }
    return {
        "status": "proposal_saved",
        "proposal_id": pid,
        "filter": param.get("name"),
        "from": old or "all values",
        "to": new or "all values",
        "note": "Nothing has changed. Waiting for the user to approve.",
    }


TOOLS = {
    "list_charts": list_charts,
    "get_chart": get_chart,
    "propose_change": propose_change,
    "get_sql": get_sql,
    "get_schema": get_schema,
    "propose_sql": propose_sql,
    "list_filters": list_filters,
    "propose_filter": propose_filter,
    "propose_layout": propose_layout,
    "propose_duplicate_chart": propose_duplicate_chart,
    "propose_duplicate_dashboard": propose_duplicate_dashboard,
}


def run_tool(ctx, name, args):
    """Run a tool Gemini asked for. Unknown names are refused; errors go back to Gemini as text."""
    fn = TOOLS.get(name)
    if fn is None:
        return {"error": f"Unknown tool '{name}'."}
    try:
        return fn(ctx, **(args or {}))
    except TypeError as e:
        return {"error": f"Bad arguments: {e}"}
    except m.MetabaseError as e:
        return {"error": f"Metabase error: {e}"}
