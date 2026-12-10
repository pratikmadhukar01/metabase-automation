"""Thin Metabase REST client. Every call to Metabase goes through here."""

import os
import time

import jwt
import requests
from dotenv import load_dotenv

from app.integrations import shapes

load_dotenv()
URL = os.environ.get("METABASE_URL", "http://localhost:3000").rstrip("/")
API_KEY = os.environ.get("METABASE_API_KEY", "")
SECRET = os.environ.get("METABASE_SECRET", "")
EMBED_TTL = int(os.environ.get("EMBED_TTL", "600"))  # guest-embed token lifetime, seconds


class MetabaseError(Exception):
    pass


class QueryFailed(MetabaseError):
    """The database refused to run a chart's query (a SQL mistake, a missing column, ...)."""


def mb(method, path, **kw):
    r = requests.request(method, f"{URL}{path}", headers={"x-api-key": API_KEY}, timeout=30, **kw)
    if r.status_code >= 400:
        raise MetabaseError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:400]}")
    try:
        return r.json()
    except ValueError:
        return {}


def get_dashboard(dashboard_id):
    return mb("GET", f"/api/dashboard/{dashboard_id}")


def get_card(card_id):
    return mb("GET", f"/api/card/{card_id}")


def update_card(card_id, fields):
    return mb("PUT", f"/api/card/{card_id}", json=fields)


def copy_card(card_id):
    """Copy a chart. On a local test database the id counter can be behind; retrying moves it on."""
    for _ in range(5):
        try:
            return mb("POST", f"/api/card/{card_id}/copy")
        except MetabaseError as e:
            if "primary key violation" not in str(e).lower():
                raise
    raise MetabaseError("Copy kept hitting an id clash")


def card_row_count(card_id):
    """Rows the chart returns (Metabase caps this at 2000), or None if it cannot be run."""
    try:
        data = mb("POST", f"/api/card/{card_id}/query")
        return len(data.get("data", {}).get("rows", []))
    except (MetabaseError, AttributeError):
        return None


def run_card(card_id):
    """Run a chart's query. Returns {'columns': [names], 'rows': n}. Raises QueryFailed if the database rejects the query.
    Metabase answers a failed query with HTTP 202 and an 'error' field, so that is checked as well."""
    data = mb("POST", f"/api/card/{card_id}/query")
    if isinstance(data, dict) and (data.get("error") or data.get("status") == "failed"):
        raise QueryFailed(str(data.get("error") or "The query failed.")[:400])
    d = (data or {}).get("data", {})
    return {"columns": [c.get("name") for c in d.get("cols", [])], "rows": len(d.get("rows", []))}


def get_database(database_id):
    return mb("GET", f"/api/database/{database_id}")


def db_metadata(database_id):
    """Tables and their columns (names and types only, never data rows)."""
    return mb("GET", f"/api/database/{database_id}/metadata")


def delete_card(card_id):
    return mb("DELETE", f"/api/card/{card_id}")


def update_dashboard(dashboard_id, fields):
    return mb("PUT", f"/api/dashboard/{dashboard_id}", json=fields)


def create_dashboard_tab(dashboard_id, name, position=None):
    """Create a new tab on a Metabase dashboard first and return the created tab with its real ID."""
    dash = get_dashboard(dashboard_id)
    existing_tabs = shapes.clean_tabs(dash.get("tabs") or [])
    new_pos = len(existing_tabs) if position is None else position
    new_tab = {"id": -1, "name": name, "position": new_pos}
    payload = {
        "dashcards": shapes.clean_dashcards(dash.get("dashcards", [])),
        "tabs": existing_tabs + [new_tab],
    }
    update_dashboard(dashboard_id, payload)
    updated = get_dashboard(dashboard_id)
    existing_ids = {t["id"] for t in existing_tabs if t.get("id") is not None}
    for tab in updated.get("tabs") or []:
        if tab.get("id") not in existing_ids and tab.get("name") == name:
            return tab
    raise MetabaseError(f"Tab '{name}' was not returned by Metabase after creation on dashboard {dashboard_id}.")


def copy_dashboard(dashboard_id, name, deep=False, collection_id=None):
    """Shallow copy (default): the draft shows the SAME charts. deep=True also copies every chart.
    Metabase refuses a shallow copy of a dashboard that has 'Dashboard Questions' (charts that live inside it), so
    then we make a deep copy instead. The result says deep_copy=True so the draft can be cleaned up properly."""
    try:
        return dict(_copy_dashboard(dashboard_id, name, deep, collection_id), deep_copy=deep)
    except MetabaseError as e:
        if deep or "dashboard questions" not in str(e).lower():
            raise
        return dict(_copy_dashboard(dashboard_id, name, True, collection_id), deep_copy=True)


def _copy_dashboard(dashboard_id, name, deep=False, collection_id=None):
    body = {"name": name, "is_deep_copy": deep}
    if collection_id is not None:
        body["collection_id"] = collection_id
    for _ in range(5):
        try:
            return mb("POST", f"/api/dashboard/{dashboard_id}/copy", json=body)
        except MetabaseError as e:
            if "primary key violation" not in str(e).lower():
                raise
    raise MetabaseError("Copy kept hitting an id clash")


def delete_dashboard(dashboard_id):
    return mb("DELETE", f"/api/dashboard/{dashboard_id}")


def delete_dashboard_with_cards(dashboard_id, keep=()):
    """Delete a dashboard made by a DEEP copy, and the chart copies that were made with it (except the ids in keep)."""
    ids = {(dc.get("card") or {}).get("id") for dc in get_dashboard(dashboard_id).get("dashcards", [])}
    delete_dashboard(dashboard_id)
    for cid in sorted(i for i in ids if i and i not in keep):
        try:
            delete_card(cid)
        except MetabaseError:
            pass  # already gone


def param_values(dashboard_id, param_id):
    """Values a filter can take, or None when Metabase cannot list them (then we do not validate)."""
    try:
        data = mb("GET", f"/api/dashboard/{dashboard_id}/params/{param_id}/values")
    except MetabaseError:
        return None
    vals = [v[0] if isinstance(v, list) and v else v for v in data.get("values", [])]
    return [str(v) for v in vals if v is not None] or None


def publish(kind, item_id, filters=()):
    """kind: 'dashboard' or 'card'. Turns embedding on."""
    mb(
        "PUT",
        f"/api/{kind}/{item_id}",
        json={"enable_embedding": True, "embedding_params": {f: "enabled" for f in filters}},
    )


_published_dashboards = set()


def publish_dashboard(dashboard_id):
    """Publish a dashboard for embedding, allowing every filter it has. Done once per process."""
    if dashboard_id in _published_dashboards:
        return
    dash = get_dashboard(dashboard_id)
    filters = [p["slug"] for p in dash.get("parameters", []) if p.get("slug")]
    publish("dashboard", dashboard_id, filters)
    _published_dashboards.add(dashboard_id)


def sign_token(kind, item_id, ttl=None):
    """Signed guest-embed token. kind: 'dashboard' or 'question'."""
    if not SECRET:
        raise MetabaseError("METABASE_SECRET is empty. Put the embedding secret in .env")
    payload = {"resource": {kind: item_id}, "params": {}, "exp": int(time.time()) + (ttl or EMBED_TTL)}
    return jwt.encode(payload, SECRET, algorithm="HS256")
