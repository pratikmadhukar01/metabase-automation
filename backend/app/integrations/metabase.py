"""Thin Metabase REST client. Every call to Metabase goes through here.

Whose call it is: inside a user's request, the user's own Metabase session (set by the web layer with as_user), so
Metabase checks their permissions and its history shows them. Outside one (the cleanup loop, scripts), and for the
few things only an admin may do (turning embedding on), the app's API key: see as_app."""

import contextvars
import hashlib
import json
import logging
import os
import time
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

import jwt
import requests
from dotenv import load_dotenv

from app.core.types import JsonDict

log = logging.getLogger(__name__)

load_dotenv()
URL = os.environ.get("METABASE_URL", "http://localhost:3000").rstrip("/")
API_KEY = os.environ.get("METABASE_API_KEY", "")
SECRET = os.environ.get("METABASE_SECRET", "")
EMBED_TTL = int(os.environ.get("EMBED_TTL", "600"))  # guest-embed token lifetime, seconds


class MetabaseError(Exception):
    pass


class QueryFailed(MetabaseError):
    """The database refused to run a chart's query (a SQL mistake, a missing column, ...)."""


class NotAllowed(MetabaseError):
    """Metabase refused because the user lacks the permission (HTTP 403): their data or collection access."""


class SignInFailed(MetabaseError):
    """Metabase did not accept the email and password."""


class SessionEnded(Exception):
    """The user's Metabase session is no longer valid (signed out, expired, deactivated): sign in again.
    Not a MetabaseError on purpose: nothing that handles a failed Metabase call may swallow it."""


# the Metabase session of the user this request is for (None = the app itself, API key), and that user's app id
_session: contextvars.ContextVar[str | None] = contextvars.ContextVar("metabase_session", default=None)
_owner: contextvars.ContextVar[int | None] = contextvars.ContextVar("metabase_session_owner", default=None)


@contextmanager
def as_user(token: str, user_id: int | None = None) -> Iterator[None]:
    """Calls inside run with this user's Metabase session."""
    marks = _session.set(token), _owner.set(user_id)
    try:
        yield
    finally:
        _session.reset(marks[0])
        _owner.reset(marks[1])


def session_owner() -> int | None:
    """The app user whose Metabase session is in use (None: the app's own key)."""
    return _owner.get() if _session.get() else None


@contextmanager
def as_app() -> Iterator[None]:
    """Calls inside run with the app's API key: only for what a user may not do themselves (turn embedding on),
    and for the app's own preview copies (cleaning them up must not depend on the user's access)."""
    mark = _session.set(None)
    try:
        yield
    finally:
        _session.reset(mark)


def identity() -> str:
    """Who calls Metabase now, as a short key (for caches: one user's answers are never shown to another)."""
    token = _session.get()
    return "app" if token is None else hashlib.sha256(token.encode()).hexdigest()[:16]


def set_session(token: str | None, user_id: int | None = None) -> None:
    """For the web layer: the rest of this request runs as this user (each request has its own context)."""
    _session.set(token)
    _owner.set(user_id if token else None)


# What this chat message already read: (who, path, params) -> the answer as text. None: nothing is remembered.
_reads: contextvars.ContextVar[dict[Any, str] | None] = contextvars.ContextVar("mb_reads", default=None)


@contextmanager
def read_once() -> Iterator[None]:
    """Inside, each thing is read from Metabase once (live: checking two suggested charts read this dashboard's
    charts again and again, 177 calls, 18 seconds). For one chat message only, and for one person at a time; any
    write forgets it all."""
    mark = _reads.set({})
    try:
        yield
    finally:
        _reads.reset(mark)


def forget_reads() -> None:
    """The next reads are fresh (before a preview is made, and after any write)."""
    seen = _reads.get()
    if seen is not None:
        seen.clear()


def _only_reads(method: str, path: str) -> bool:
    return method == "GET" or (method == "POST" and (path == "/api/dataset" or path.endswith("/query")))


def mb(method: str, path: str, **kw: Any) -> Any:
    seen = _reads.get()
    if seen is None:
        return _call(method, path, **kw)[0]
    if method != "GET":
        try:
            return _call(method, path, **kw)[0]
        finally:  # also after a failed write: it may have happened
            if not _only_reads(method, path):
                seen.clear()
    key = (identity(), path, repr(sorted(kw.items())))
    if key in seen:
        return json.loads(seen[key])  # a fresh copy each time: callers may change what they get
    out, text = _call(method, path, **kw)
    if text is not None:
        seen[key] = text
    return out


def _call(method: str, path: str, **kw: Any) -> tuple[Any, str | None]:
    """One request: (the answer, its text when it was JSON)."""
    started = time.perf_counter()
    token = _session.get()
    headers = {"X-Metabase-Session": token} if token else {"x-api-key": API_KEY}
    try:
        r = requests.request(method, f"{URL}{path}", headers=headers, timeout=30, **kw)
    except requests.RequestException as e:
        log.warning("Metabase %s %s unreachable: %s", method, path, type(e).__name__)
        raise MetabaseError(f"{method} {path} -> could not reach Metabase ({type(e).__name__})") from e
    ms = (time.perf_counter() - started) * 1000
    log.debug("Metabase %s %s -> %d in %.0f ms", method, path, r.status_code, ms)
    if r.status_code >= 400:
        log.warning("Metabase %s %s -> HTTP %d in %.0f ms", method, path, r.status_code, ms)
        if r.status_code == 401 and token:
            raise SessionEnded("Your Metabase session has ended. Please sign in again.")
        if r.status_code == 403:
            raise NotAllowed(f"{method} {path} -> HTTP 403: {r.text[:400]}")
        raise MetabaseError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:400]}")
    try:
        return r.json(), r.text
    except ValueError:
        return {}, None


# ---------------------------------------------------------------- signing in, and what a user may see
def sign_in(email: str, password: str) -> str:
    """The user's own Metabase session token. Raises SignInFailed when Metabase refuses the email and password."""
    try:
        r = requests.post(f"{URL}/api/session", json={"username": email, "password": password}, timeout=30)
    except requests.RequestException as e:
        raise MetabaseError(f"could not reach Metabase ({type(e).__name__})") from e
    if r.status_code in (400, 401):
        raise SignInFailed("Wrong email or password.")
    if r.status_code == 429:
        raise SignInFailed("Metabase says: too many attempts. Please wait a few minutes.")
    if r.status_code >= 400 or not isinstance(r.json(), dict) or not r.json().get("id"):
        raise MetabaseError(f"POST /api/session -> HTTP {r.status_code}")
    return str(r.json()["id"])


def sign_out(token: str) -> None:
    """End the user's Metabase session (it stops working at once)."""
    try:
        requests.delete(f"{URL}/api/session", headers={"X-Metabase-Session": token}, timeout=10)
    except requests.RequestException as e:
        log.warning("could not end a Metabase session: %s", type(e).__name__)


def current_user() -> JsonDict:
    """The Metabase user of this session: id, email, name, superuser or not, personal collection."""
    me = mb("GET", "/api/user/current")
    return {
        "metabase_user_id": me["id"],
        "email": me.get("email") or "",
        "name": me.get("common_name") or me.get("email") or "",
        "is_superuser": bool(me.get("is_superuser")),
        "personal_collection_id": me.get("personal_collection_id"),
        "group_ids": list(me.get("group_ids") or []),
    }


def visible_dashboards() -> list[JsonDict]:
    """Every dashboard this session may open, as Metabase decides: [{id, name, can_write, collection_id}]."""
    out: list[JsonDict] = []
    offset = 0
    while True:
        page = mb(  # in-place: read live (the default search index lags: a deleted dashboard stays listed a while)
            "GET",
            "/api/search",
            params={"models": "dashboard", "limit": 200, "offset": offset, "search_engine": "in-place"},
        )
        rows = page.get("data") if isinstance(page, dict) else page
        for d in rows or []:
            if d.get("model", "dashboard") == "dashboard" and not d.get("archived"):
                out.append({"id": d["id"], "name": d.get("name") or f"Dashboard {d['id']}",
                            "can_write": bool(d.get("can_write")),
                            "collection_id": (d.get("collection") or {}).get("id")})  # fmt: skip
        total = page.get("total") if isinstance(page, dict) else None
        offset += 200
        if not rows or total is None or offset >= total:
            break
    return sorted(out, key=lambda d: str(d["name"]).lower())


def access(dashboard_id: int) -> str | None:
    """'write', 'read' or None (no access, or no such dashboard) for this session, asked fresh from Metabase."""
    try:
        dash = get_dashboard(dashboard_id)
    except MetabaseError as e:
        if "HTTP 403" in str(e) or "HTTP 404" in str(e):
            return None
        raise
    if dash.get("archived"):
        return None
    return "write" if dash.get("can_write") else "read"


def can_read_card(card_id: int) -> bool:
    try:
        return not get_card(card_id).get("archived")
    except MetabaseError as e:
        if "HTTP 403" in str(e) or "HTTP 404" in str(e):
            return False
        raise


def get_dashboard(dashboard_id: int) -> JsonDict:
    return mb("GET", f"/api/dashboard/{dashboard_id}")


def get_card(card_id: int) -> JsonDict:
    return mb("GET", f"/api/card/{card_id}")


def update_card(card_id: int, fields: JsonDict) -> Any:
    return mb("PUT", f"/api/card/{card_id}", json=fields)


COPY_FIELDS = (
    "name",
    "description",
    "display",
    "type",
    "dataset_query",
    "visualization_settings",
    "parameters",
    "parameter_mappings",
    "result_metadata",
    "collection_id",
)


def copy_card(card_id: int) -> JsonDict:
    """Copy a chart into its collection, never into a dashboard. Metabase's own copy keeps a Dashboard Question
    inside its dashboard, which shows the copy on that live dashboard at once: a preview draft would then be seen
    by everyone before anyone approved it. So the copy is made from the chart's fields, without its dashboard.
    On a local test database the id counter can be behind; retrying moves it on."""
    src = get_card(card_id)
    body = {k: src[k] for k in COPY_FIELDS if src.get(k) is not None}
    body.setdefault("visualization_settings", {})
    for _ in range(5):
        try:
            made = mb("POST", "/api/card", json=body)
            break
        except MetabaseError as e:
            if "primary key violation" not in str(e).lower():
                raise
    else:
        raise MetabaseError("Copy kept hitting an id clash")
    if made.get("dashboard_id"):  # never expected: a copy inside a dashboard would show there unapproved
        delete_card(made["id"])
        raise MetabaseError("Metabase put the chart copy inside a dashboard; it was deleted again.")
    return made


def card_row_count(card_id: int) -> int | None:
    """Rows the chart returns (Metabase caps this at 2000), or None if it cannot be run."""
    try:
        data = mb("POST", f"/api/card/{card_id}/query")
        return len(data.get("data", {}).get("rows", []))
    except (MetabaseError, AttributeError):
        return None


def run_card(card_id: int) -> JsonDict:
    """Run a chart's query. Returns {'columns': [names], 'rows': n}. Raises QueryFailed if the database rejects the query.
    Metabase answers a failed query with HTTP 202 and an 'error' field, so that is checked as well."""
    data = mb("POST", f"/api/card/{card_id}/query")
    if isinstance(data, dict) and (data.get("error") or data.get("status") == "failed"):
        raise QueryFailed(str(data.get("error") or "The query failed.")[:400])
    d = (data or {}).get("data", {})
    return {"columns": [c.get("name") for c in d.get("cols", [])], "rows": len(d.get("rows", []))}


def run_dashcard(dashboard_id: int, dashcard_id: int, card_id: int, parameters: list[JsonDict]) -> JsonDict:
    """A chart's result as it shows on its dashboard, with the given filter values ([] for none), as the signed-in
    user: {"cols": [Metabase's column info], "rows": [...]}. Raises QueryFailed when the database rejects it."""
    data = mb("POST", f"/api/dashboard/{dashboard_id}/dashcard/{dashcard_id}/card/{card_id}/query",
              json={"parameters": parameters})  # fmt: skip
    if isinstance(data, dict) and (data.get("error") or data.get("status") == "failed"):
        raise QueryFailed(str(data.get("error") or "The query failed.")[:400])
    d = (data or {}).get("data") or {}
    return {"cols": d.get("cols") or [], "rows": d.get("rows") or []}


def run_query(dataset_query: JsonDict) -> JsonDict:
    """Run a query that is not saved anywhere (an answer to a question no chart shows), as the signed-in user:
    {"cols": [...], "rows": [...]}. Raises QueryFailed when the database rejects it."""
    data = mb("POST", "/api/dataset", json=dataset_query)
    if isinstance(data, dict) and (data.get("error") or data.get("status") == "failed"):
        raise QueryFailed(str(data.get("error") or "The query failed.")[:400])
    d = (data or {}).get("data") or {}
    return {"cols": d.get("cols") or [], "rows": d.get("rows") or []}


def _column(card_id: int, column: str) -> list[Any] | None:
    """One column of a chart's result (None when the result has no such column)."""
    data = mb("POST", f"/api/card/{card_id}/query")
    d = (data or {}).get("data") or {}
    names = [c.get("name") for c in d.get("cols", [])]
    if column not in names:
        return None
    i = names.index(column)
    return [r[i] for r in d.get("rows", []) if len(r) > i]


def column_max(card_id: int, column: str) -> float | None:
    """The largest absolute value in one numeric column of a chart's result (None if it has none). Used only inside
    the app (is a "percent" column stored as 0.25 or as 25?); never sent to Gemini."""
    values = [abs(v) for v in _column(card_id, column) or [] if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return max(values) if values else None


def small_slices(card_id: int, label: str, metric: str, threshold_pct: float) -> set[str]:
    """The pie slices Metabase groups into "Other": under threshold_pct of the total. Used only inside the app (a
    colour for such a slice never shows, BUG-33); the numbers are never sent to Gemini."""
    data = (mb("POST", f"/api/card/{card_id}/query") or {}).get("data") or {}
    names = [c.get("name") for c in data.get("cols", [])]
    if label not in names or metric not in names:
        return set()
    i, j = names.index(label), names.index(metric)
    sums: dict[str, float] = {}
    for r in data.get("rows", []):
        v = r[j] if len(r) > j else None
        if r[i] is not None and isinstance(v, (int, float)) and not isinstance(v, bool):
            sums[str(r[i])] = sums.get(str(r[i]), 0.0) + float(v)
    total = sum(abs(v) for v in sums.values())
    return {k for k, v in sums.items() if total and abs(v) / total * 100 < threshold_pct}


def column_values(card_id: int, column: str, limit: int = 50) -> list[str]:
    """The distinct values of a category column, in order (the series or slices a chart colours separately: "UPI",
    "Card"). Labels only, like a filter's choices; numbers are never read here."""
    out: dict[str, None] = {}
    for v in _column(card_id, column) or []:
        if v is not None:
            out.setdefault(str(v), None)
        if len(out) >= limit:
            break
    return list(out)


def field_values(field_id: int) -> tuple[list[str], bool] | None:
    """A text column's values as Metabase lists them for filters, and whether there are more than it lists.
    None when Metabase keeps no list for it (or it cannot be read)."""
    try:
        got = mb("GET", f"/api/field/{int(field_id)}/values")
    except Exception:  # noqa: BLE001 - a hint only: without it the value is used as given
        return None
    if not isinstance(got, dict) or not isinstance(got.get("values"), list):
        return None
    vals = [str(v[0]) for v in got["values"] if isinstance(v, list) and v and v[0] is not None]
    return (vals, bool(got.get("has_more_values"))) if vals else None


def get_database(database_id: int) -> JsonDict:
    return mb("GET", f"/api/database/{database_id}")


def databases() -> list[JsonDict]:
    """The databases the current user may see, with whether they may write SQL there (native_permissions) and the
    default schema. Connection details in the answer are never passed on."""
    found = mb("GET", "/api/database")
    return list(found.get("data", []) if isinstance(found, dict) else found or [])


def query_permissions(database_id: int) -> dict[int, JsonDict]:
    """{group id: that group's permissions on this database} from Metabase's permission graph ("view-data",
    "create-queries" per database or per schema). Read with the app's key: users may not read the graph."""
    with as_app():
        graph = mb("GET", f"/api/permissions/graph/db/{database_id}")
    out = {}
    for gid, dbs in (graph.get("groups") or {}).items():
        rights = dbs.get(str(database_id)) or dbs.get(database_id)
        if isinstance(rights, dict):
            out[int(gid)] = rights
    return out


def db_metadata(database_id: int) -> JsonDict:
    """Tables and their columns (names and types only, never data rows)."""
    return mb("GET", f"/api/database/{database_id}/metadata")


def delete_card(card_id: int) -> Any:
    return mb("DELETE", f"/api/card/{card_id}")


def update_dashboard(dashboard_id: int, fields: JsonDict) -> Any:
    return mb("PUT", f"/api/dashboard/{dashboard_id}", json=fields)


def copy_dashboard(dashboard_id: int, name: str, deep: bool = False, collection_id: int | None = None) -> JsonDict:
    """Shallow copy (default): the draft shows the SAME charts. deep=True also copies every chart.
    Metabase refuses a shallow copy of a dashboard that has 'Dashboard Questions' (charts that live inside it), so
    then we make a deep copy instead. The result says deep_copy=True so the draft can be cleaned up properly, and a
    deep copy lists the chart copies it made (card_ids): they are deleted with it, even if a change took one off."""
    try:
        made = dict(_copy_dashboard(dashboard_id, name, deep, collection_id), deep_copy=deep)
    except MetabaseError as e:
        if deep or "dashboard questions" not in str(e).lower():
            raise
        made = dict(_copy_dashboard(dashboard_id, name, True, collection_id), deep_copy=True)
    if made["deep_copy"]:
        cards = get_dashboard(made["id"]).get("dashcards", [])
        made["card_ids"] = sorted({(dc.get("card") or {}).get("id") for dc in cards} - {None})
        for dc in cards:  # Metabase names each chart copy "X - Duplicate": the copy keeps the real names (BUG-02)
            card = dc.get("card") or {}
            name = str(card.get("name") or "")
            if card.get("id") and name.endswith(DUPLICATE_SUFFIX):
                update_card(card["id"], {"name": name[: -len(DUPLICATE_SUFFIX)]})
    return made


DUPLICATE_SUFFIX = " - Duplicate"


def _copy_dashboard(dashboard_id: int, name: str, deep: bool = False, collection_id: int | None = None) -> JsonDict:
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


def delete_dashboard(dashboard_id: int) -> Any:
    return mb("DELETE", f"/api/dashboard/{dashboard_id}")


def delete_dashboard_with_cards(
    dashboard_id: int, keep: Collection[int | None] = (), copied: Iterable[int] = ()
) -> None:
    """Delete a dashboard made by a DEEP copy, and the chart copies that were made with it (except the ids in keep):
    the ones on it now, and `copied` (the ones it was made with, in case a change took some off)."""
    ids = {(dc.get("card") or {}).get("id") for dc in get_dashboard(dashboard_id).get("dashcards", [])} | set(copied)
    delete_dashboard(dashboard_id)
    for cid in sorted(i for i in ids if i and i not in keep):
        try:
            delete_card(cid)
        except MetabaseError:
            pass  # already gone


def param_values(dashboard_id: int, param_id: str) -> list[str] | None:
    """Values a filter can take, or None when Metabase cannot list them (then we do not validate)."""
    try:
        data = mb("GET", f"/api/dashboard/{dashboard_id}/params/{param_id}/values")
    except MetabaseError:
        return None
    vals = [v[0] if isinstance(v, list) and v else v for v in data.get("values", [])]
    return [str(v) for v in vals if v is not None] or None


def publish(kind: str, item_id: int, filters: Iterable[str] = ()) -> None:
    """kind: 'dashboard' or 'card'. Turns embedding on (only an admin may: the app's API key)."""
    with as_app():
        mb(
            "PUT",
            f"/api/{kind}/{item_id}",
            json={"enable_embedding": True, "embedding_params": {f: "enabled" for f in filters}},
        )


_published_dashboards: dict[int, frozenset[str]] = {}  # dashboard id -> the filters it was published with


def publish_dashboard(dashboard_id: int) -> None:
    """Publish a dashboard for embedding, allowing every filter it has. An embedded dashboard hides a filter that is
    not allowed here, so this runs again whenever the dashboard's filters changed (for example a new filter)."""
    dash = get_dashboard(dashboard_id)
    filters = frozenset(p["slug"] for p in dash.get("parameters", []) if p.get("slug"))
    if _published_dashboards.get(dashboard_id) == filters and dash.get("enable_embedding", True):
        return
    publish("dashboard", dashboard_id, sorted(filters))
    _published_dashboards[dashboard_id] = filters


def sign_token(kind: str, item_id: int, ttl: int | None = None) -> str:
    """Signed guest-embed token. kind: 'dashboard' or 'question'."""
    if not SECRET:
        raise MetabaseError("METABASE_SECRET is empty. Put the embedding secret in .env")
    payload = {"resource": {kind: item_id}, "params": {}, "exp": int(time.time()) + (ttl or EMBED_TTL)}
    return jwt.encode(payload, SECRET, algorithm="HS256")
