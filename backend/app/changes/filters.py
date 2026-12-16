"""Dashboard filter defaults: turning what the user said into a filter value, and preview -> approve -> undo."""

from typing import Any

from app.changes.drafts import discard_draft, no_backup
from app.core import periods
from app.core.types import BackupFn, JsonDict, Proposal
from app.integrations import metabase as m

ALL = "All values"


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


DATE_HELP = (
    "For a date filter give the period the user named: a year (2017), a month (March 2018), a quarter (Q3 2017), "
    "two dates (2017-01-01 to 2017-06-30), the last N days/weeks/months/years (the last 12 months), this or last "
    "week/month/quarter/year, today or yesterday."
)


def date_default(value: str, param_type: Any = None) -> tuple[Any, str | None]:
    """A date filter's stored value for the period named (app/core/periods.py), in the form this filter type takes."""
    p = periods.read(value)
    if p is None:
        return None, f"'{value}' is not a period this app can read. {DATE_HELP}"
    return periods.to_param(p, str(param_type or "date/all-options"))


CLEAR_WORDS = {"", "all", "none", "clear", "nothing", "no filter", "remove", "reset"}


def default_text(param: JsonDict) -> str | None:
    """A filter's default value as plain text; None means 'no default' (all values)."""
    d = param.get("default")
    if d is None or d == [] or d == "":
        return None
    if isinstance(d, str):  # a date filter's stored period ("past12months"): in words, like the user said it
        p = periods.read(d)
        return periods.words(p) if p is not None else d
    return ", ".join(str(x) for x in d) if isinstance(d, list) else str(d)


def is_date(param: JsonDict) -> bool:
    return str(param.get("type", "")).startswith("date/")


def is_number(param: JsonDict) -> bool:
    return str(param.get("type", "")).startswith("number/")


def find_param(dash: JsonDict, name: str | None) -> JsonDict | None:
    name = (name or "").strip().lower()
    for p in dash.get("parameters", []):
        if name in (str(p.get("name", "")).lower(), str(p.get("id", "")).lower(), str(p.get("slug", "")).lower()):
            return p
    return None


def build_default(dashboard_id: int, param: JsonDict, new_value: str | None) -> tuple[Any, str | None]:
    """Turn what the user said into the value Metabase stores. Returns (default, error); default None = clear."""
    value = (new_value or "").strip()
    if value.lower() in CLEAR_WORDS:
        return None, None
    if is_date(param):
        return date_default(value, param.get("type"))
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


def _with_default(params: list[JsonDict], param_id: str, default: Any) -> list[JsonDict]:
    """A copy of a dashboard's filter list with one filter's default changed (None clears it)."""
    out = []
    for prm in params:
        prm = dict(prm)
        if prm.get("id") == param_id:
            if default is None:
                prm.pop("default", None)
            else:
                prm["default"] = default
        out.append(prm)
    return out


def _param(dash: JsonDict, param_id: str) -> JsonDict | None:
    return next((x for x in dash.get("parameters", []) if x.get("id") == param_id), None)


def current_filter_text(p: Proposal) -> str:
    prm = _param(m.get_dashboard(p["dashboard_id"]), p["param_id"])
    return (default_text(prm) if prm else None) or ALL


def preview_filter(p: Proposal) -> JsonDict:
    """Copy the whole dashboard and set the new filter value on the COPY. The live dashboard is untouched."""
    dash = m.get_dashboard(p["dashboard_id"])
    if _param(dash, p["param_id"]) is None:
        raise m.MetabaseError("That filter no longer exists on the dashboard.")
    draft = m.copy_dashboard(p["dashboard_id"], f"[Draft] {dash.get('name', 'Dashboard')}")
    p["draft_id"] = draft["id"]
    p["draft_deep"] = bool(draft.get("deep_copy"))
    p["draft_cards"] = draft.get("card_ids") or []  # a deep copy's chart copies, deleted with it
    try:
        m.update_dashboard(
            draft["id"], {"parameters": _with_default(dash["parameters"], p["param_id"], p["new_default"])}
        )
        m.publish_dashboard(draft["id"])
    except Exception:
        discard_draft(p)
        raise
    return {"draft_id": draft["id"]}


def approve_filter(p: Proposal, backup: BackupFn = no_backup) -> JsonDict:
    fresh = m.get_dashboard(p["dashboard_id"])
    prm = _param(fresh, p["param_id"])
    now = (default_text(prm) if prm else None) or ALL
    if prm is None or now != p["old"]:
        return {
            "status": "stale",
            "message": "This filter was changed by someone else since the proposal. Please ask again.",
        }
    p["before_state"] = {"parameters": fresh["parameters"]}
    backup_id = backup(f"dashboard_{p['dashboard_id']}", p["before_state"])
    m.update_dashboard(
        p["dashboard_id"], {"parameters": _with_default(fresh["parameters"], p["param_id"], p["new_default"])}
    )
    discard_draft(p)
    p["status"] = "applied"
    return {"status": "applied", "backup_id": backup_id}


def undo_filter(p: Proposal) -> JsonDict:
    """Put back this filter's old default. Filters added or changed by someone else since are kept."""
    old = _param({"parameters": p["before_state"]["parameters"]}, p["param_id"]) or {}
    fresh = m.get_dashboard(p["dashboard_id"])
    params = [dict(x) for x in fresh.get("parameters") or []]
    for x in params:
        if x.get("id") == p["param_id"]:
            x.pop("default", None)
            if "default" in old:
                x["default"] = old["default"]
    m.update_dashboard(p["dashboard_id"], {"parameters": params})
    p["status"] = "undone"
    return {"status": "undone"}
