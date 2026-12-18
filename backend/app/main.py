"""Web layer (FastAPI). Thin on purpose: every rule lives in service.py.

Run from backend/:  python -m uvicorn app.main:app --reload --timeout-graceful-shutdown 5
then open http://localhost:8000
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from app.ai import agent
from app.ai.plain import for_user
from app.core import config, tracing
from app.core.logs import request_id, setup_logging
from app.core.types import JsonDict
from app.db.store import Store
from app.integrations import metabase as m
from app.services.service import ConfirmFirst, Service, ServiceError, public

setup_logging()
log = logging.getLogger(__name__)
FRONTEND = Path(__file__).resolve().parents[2] / "frontend"  # the web page lives in <repo>/frontend

store = Store(config.DATABASE_URL)
service = Service(store)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async def cleanup_loop() -> None:
        while True:
            try:
                n = await asyncio.to_thread(service.cleanup, config.DRAFT_TTL_MIN)
                if n:
                    log.info("cleanup: removed %d abandoned preview draft(s)", n)
            except Exception:  # never let the loop die
                log.exception("cleanup failed")
            await asyncio.sleep(600)

    tracing.setup()  # traces to Phoenix when PHOENIX_URL is set in .env; off otherwise
    task = asyncio.create_task(cleanup_loop())
    yield
    task.cancel()
    tracing.shutdown()  # send what is still waiting


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=config.env("SESSION_SECRET", required=True),
    max_age=8 * 3600,
    same_site="lax",
    https_only=config.env("HTTPS_ONLY", "0") == "1",
)


@app.middleware("http")
async def request_log(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Give every request an id (in every log line and the X-Request-ID header) and log how long it took."""
    token = request_id.set(uuid.uuid4().hex[:8])
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        log.exception("%s %s failed", request.method, request.url.path)
        raise
    finally:
        ms = (time.perf_counter() - started) * 1000
    if request.url.path.startswith("/api/"):
        log.info("%s %s -> %d in %.0f ms", request.method, request.url.path, response.status_code, ms)
    response.headers["X-Request-ID"] = request_id.get()
    request_id.reset(token)
    return response


@app.exception_handler(ServiceError)
async def on_service_error(request: Request, exc: ServiceError) -> JSONResponse:
    # a tool's refusal is written for the AI ("... propose_query still work"): people see only its plain sentences
    return JSONResponse({"detail": for_user(exc.message, "That cannot be done here.")}, status_code=exc.status)


@app.exception_handler(ConfirmFirst)
async def on_confirm_first(request: Request, exc: ConfirmFirst) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(m.SessionEnded)
async def on_session_ended(request: Request, exc: m.SessionEnded) -> JSONResponse:
    request.session.clear()  # their Metabase session ended (signed out there, expired, deactivated)
    return JSONResponse({"detail": "Your Metabase session has ended. Please sign in again."}, status_code=401)


@app.exception_handler(m.MetabaseError)
async def on_metabase_error(request: Request, exc: m.MetabaseError) -> JSONResponse:
    log.error("Metabase error: %s", exc)  # details stay in the server log; the user gets a plain message
    return JSONResponse({"detail": "Metabase could not complete that request."}, status_code=502)


async def current_user(request: Request) -> JsonDict:
    """The signed-in user. The rest of the request then calls Metabase with their own session, so Metabase applies
    their permissions (async on purpose: what it sets here is seen by the route, which runs in a worker thread)."""
    user = await run_in_threadpool(service.session_user, dict(request.session))
    if not user:
        request.session.clear()  # signed out, blocked here, or an old session: sign in again
        raise HTTPException(401, "Please sign in.")
    m.set_session(user["metabase_session"], user["id"])
    return user


# ---------------- request bodies ----------------
class LoginBody(BaseModel):
    email: str = Field(max_length=255)  # the Metabase account's email (users.username column size)
    password: str = Field(max_length=1000)


class TokenBody(BaseModel):
    entityType: str
    entityId: Any
    customContext: Optional[Any] = None


class ChatBody(BaseModel):
    message: str
    idea: str | None = None  # the suggestion being tried ("Try it"), if any


class ThumbsBody(BaseModel):
    value: int  # 1 good, -1 bad, 0 clear
    note: str | None = None


class FeedbackBody(BaseModel):
    key: str
    action: str  # used | dismissed


class NewDashboardBody(BaseModel):
    name: str = Field(max_length=200)
    tabs: list[str] = Field(default_factory=list, max_length=20)


class KeepBody(BaseModel):
    keep: list[int]  # positions (from 0) of the changes in a group to keep


class DevProposeBody(BaseModel):
    dashboard_id: int
    chart_id: int = 0
    field: str
    new_value: str  # for field "filter": "FilterName=value", for example "City=Mumbai"


# ---------------- routes ----------------
@app.get("/api/config")
def get_config() -> JsonDict:
    return {"metabaseUrl": config.METABASE_URL, "devMode": config.DEV_MODE}


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request) -> JsonDict:
    """Sign in with the Metabase account. Metabase checks the password; only its session token is kept."""
    user, token = service.login(body.email, body.password)
    request.session.clear()
    request.session.update(service.session_for(user, token))
    return {"username": user["username"], "name": user.get("name")}


@app.post("/api/auth/logout")
def logout(request: Request) -> JsonDict:
    service.logout(dict(request.session))
    request.session.clear()
    return {"ok": True}


@app.get("/api/me")
def me(user: JsonDict = Depends(current_user)) -> JsonDict:
    """Who is signed in, and every dashboard Metabase lets them open now (can_write: they may change it)."""
    return {
        "username": user["username"],
        "name": user.get("name") or user["username"],
        "dashboards": service.visible_dashboards(user["id"]),
        "is_admin": service.is_admin(user),
    }


@app.post("/api/embed/token")
def embed_token(body: TokenBody, user: JsonDict = Depends(current_user)) -> JsonDict:
    """The guest embed calls this whenever it needs a (new) token. Login and ownership are checked every time."""
    entity_id = body.entityId
    if isinstance(entity_id, str) and entity_id.isdigit():
        entity_id = int(entity_id)
    return {"jwt": service.embed_token(user["id"], body.entityType, entity_id)}


@app.post("/api/dashboards/{dashboard_id}/chat")
def chat(dashboard_id: int, body: ChatBody, user: JsonDict = Depends(current_user)) -> JsonDict:
    return service.chat(user["id"], dashboard_id, body.message, agent, body.idea)


@app.get("/api/dashboards/{dashboard_id}/suggestions")
def suggestions(dashboard_id: int, user: JsonDict = Depends(current_user)) -> JsonDict:
    return service.suggestions(user["id"], dashboard_id)


@app.post("/api/dashboards/{dashboard_id}/suggestions/ideas")
def make_ideas(dashboard_id: int, user: JsonDict = Depends(current_user)) -> JsonDict:
    return service.make_ideas(user["id"], dashboard_id, agent.shared_model())


@app.post("/api/dashboards/{dashboard_id}/suggestions/feedback")
def suggestion_feedback(dashboard_id: int, body: FeedbackBody, user: JsonDict = Depends(current_user)) -> JsonDict:
    service.suggestion_feedback(user["id"], dashboard_id, body.key, body.action)
    return {"ok": True}


@app.post("/api/dashboards/{dashboard_id}/new-dashboard")
def new_dashboard(dashboard_id: int, body: NewDashboardBody, user: JsonDict = Depends(current_user)) -> JsonDict:
    """The "+" button: an empty dashboard (with empty tabs if asked), previewed like any change."""
    return public(service.propose_empty_dashboard(user["id"], dashboard_id, body.name, body.tabs))


@app.get("/api/dashboards/{dashboard_id}/preferences")
def preferences(dashboard_id: int, user: JsonDict = Depends(current_user)) -> JsonDict:
    return service.preferences(user["id"], dashboard_id)


@app.delete("/api/dashboards/{dashboard_id}/preferences/{pref_id}")
def forget_preference(dashboard_id: int, pref_id: int, user: JsonDict = Depends(current_user)) -> JsonDict:
    return service.forget_preference(user["id"], dashboard_id, pref_id)


@app.post("/api/traces/{trace_id}/feedback")
def thumbs(trace_id: int, body: ThumbsBody, user: JsonDict = Depends(current_user)) -> JsonDict:
    service.feedback(user["id"], trace_id, body.value, body.note)
    return {"ok": True}


@app.get("/api/admin/metrics")
def metrics(days: int = 30, user: JsonDict = Depends(current_user)) -> JsonDict:
    return service.metrics(user, days)


@app.get("/api/dashboards/{dashboard_id}/charts")
def charts(dashboard_id: int, user: JsonDict = Depends(current_user)) -> list[JsonDict]:
    return service.charts(user["id"], dashboard_id)


@app.get("/api/dashboards/{dashboard_id}/filters")
def filters(dashboard_id: int, user: JsonDict = Depends(current_user)) -> list[JsonDict]:
    return service.filters(user["id"], dashboard_id)


@app.get("/api/dashboards/{dashboard_id}/messages")
def messages(dashboard_id: int, user: JsonDict = Depends(current_user)) -> list[JsonDict]:
    return service.messages(user["id"], dashboard_id)


@app.get("/api/dashboards/{dashboard_id}/history")
def history(dashboard_id: int, response: Response, every: bool = False,
            user: JsonDict = Depends(current_user)) -> list[JsonDict]:  # fmt: skip
    response.headers["X-Total-Count"] = str(service.history_total(user["id"], dashboard_id))
    return service.history(user["id"], dashboard_id, every)


@app.get("/api/proposals/{proposal_id}")
def proposal(proposal_id: str, user: JsonDict = Depends(current_user)) -> JsonDict:
    return public(service.proposal(user["id"], proposal_id))


@app.post("/api/proposals/{proposal_id}/approve")
def approve(proposal_id: str, user: JsonDict = Depends(current_user)) -> JsonDict:
    return public(service.approve(user["id"], proposal_id))


@app.post("/api/proposals/{proposal_id}/keep")
def keep_only(proposal_id: str, body: KeepBody, user: JsonDict = Depends(current_user)) -> JsonDict:
    """Some changes of a group were unticked: a new preview of the rest replaces this one."""
    return public(service.keep_only(user["id"], proposal_id, body.keep))


@app.post("/api/proposals/{proposal_id}/reject")
def reject(proposal_id: str, user: JsonDict = Depends(current_user)) -> JsonDict:
    return public(service.reject(user["id"], proposal_id))


@app.post("/api/proposals/{proposal_id}/undo")
def undo(proposal_id: str, user: JsonDict = Depends(current_user)) -> JsonDict:
    return public(service.undo(user["id"], proposal_id))


@app.post("/api/dev/propose")
def dev_propose(body: DevProposeBody, user: JsonDict = Depends(current_user)) -> JsonDict:
    """Test door that stands in for Gemini. Only exists when DEV_MODE=1."""
    if not config.DEV_MODE:
        raise HTTPException(404, "Not found.")
    if body.field == "filter":
        name, _, value = body.new_value.partition("=")
        p = service.propose_filter(user["id"], body.dashboard_id, name.strip(), value.strip(), "dev test")
    elif body.field == "duplicate_chart":
        p = service.propose_duplicate_chart(
            user["id"], body.dashboard_id, body.chart_id, body.new_value.strip() or None, None, "dev test"
        )
    elif body.field == "duplicate_dashboard":
        p = service.propose_duplicate_dashboard(
            user["id"], body.dashboard_id, body.new_value.strip() or None, "dev test"
        )
    elif body.field == "sql":
        p = service.propose_sql(
            user["id"], body.dashboard_id, body.chart_id, body.new_value, "SQL changed (dev test)", "dev test"
        )
    elif body.field == "query":
        try:
            spec = json.loads(body.new_value)
        except ValueError:
            raise HTTPException(400, "value must be the query as JSON")
        p = service.propose_query(
            user["id"], body.dashboard_id, body.chart_id, spec, "Data changed (dev test)", "dev test"
        )
    elif body.field == "build":
        try:
            spec = json.loads(body.new_value)
        except ValueError:
            raise HTTPException(400, 'value must be JSON like {"tool": "propose_add_tab", "name": "Trends"}')
        tool = str(spec.pop("tool", ""))
        if not tool.startswith("propose_"):
            raise HTTPException(400, "tool must be one of the propose_ tools")
        p = service.propose_tool(user["id"], body.dashboard_id, tool, spec, "dev test")
    elif body.field == "bundle":
        try:
            calls = json.loads(body.new_value)
        except ValueError:
            raise HTTPException(400, 'value must be a JSON list like [{"tool": "propose_add_tab", "name": "Trends"}]')
        if not isinstance(calls, list) or not all(str(c.get("tool", "")).startswith("propose_") for c in calls):
            raise HTTPException(400, "each change needs a propose_ tool")
        p = service.propose_many(user["id"], body.dashboard_id, calls, "dev test")
    elif body.field == "new_chart":
        title, _, sql = body.new_value.partition("|||")
        p = service.propose_duplicate_chart(
            user["id"],
            body.dashboard_id,
            body.chart_id,
            title.strip() or None,
            None,
            "dev test",
            new_sql=sql.strip(),
            explain="A new chart (dev test)",
        )
    elif body.field == "layout":
        p = service.propose_layout(user["id"], body.dashboard_id, body.chart_id, body.new_value.strip(), "dev test")
    else:
        p = service.propose(user["id"], body.dashboard_id, body.chart_id, body.field, body.new_value, "dev test")
    return public(p)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(FRONTEND / "index.html")
