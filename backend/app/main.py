"""Web layer (FastAPI). Thin on purpose: every rule lives in service.py.

Run from backend/:  uvicorn app.main:app --reload        then open http://localhost:8000
"""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

from app.ai import agent
from app.core import config
from app.db.store import Store
from app.integrations import metabase as m
from app.services.service import Service, ServiceError, public

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"  # the web page lives in <repo>/frontend

store = Store(config.DATABASE_URL)
service = Service(store)


@asynccontextmanager
async def lifespan(app):
    async def cleanup_loop():
        while True:
            try:
                n = await asyncio.to_thread(service.cleanup, config.DRAFT_TTL_MIN)
                if n:
                    print(f"cleanup: removed {n} abandoned preview draft(s)")
            except Exception as e:  # never let the loop die
                print("cleanup error:", e)
            await asyncio.sleep(600)

    task = asyncio.create_task(cleanup_loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=config.env("SESSION_SECRET", required=True),
    max_age=8 * 3600,
    same_site="lax",
    https_only=config.env("HTTPS_ONLY", "0") == "1",
)


@app.exception_handler(ServiceError)
async def on_service_error(request, exc):
    return JSONResponse({"detail": exc.message}, status_code=exc.status)


@app.exception_handler(m.MetabaseError)
async def on_metabase_error(request, exc):
    print("Metabase error:", exc)  # details stay in the server log
    return JSONResponse({"detail": "Metabase could not complete that request."}, status_code=502)


def current_user(request: Request):
    uid = request.session.get("uid")
    user = store.get_user(uid) if uid else None
    if not user:
        raise HTTPException(401, "Please log in.")
    return user


# ---------------- request bodies ----------------
class LoginBody(BaseModel):
    username: str
    password: str


class TokenBody(BaseModel):
    entityType: str
    entityId: Any
    customContext: Optional[Any] = None


class ChatBody(BaseModel):
    message: str


class DevProposeBody(BaseModel):
    dashboard_id: int
    chart_id: int = 0
    field: str
    new_value: str  # for field "filter": "FilterName=value", for example "City=Mumbai"


# ---------------- routes ----------------
@app.get("/api/config")
def get_config():
    return {"metabaseUrl": config.METABASE_URL, "devMode": config.DEV_MODE}


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request):
    user = service.login(body.username.strip(), body.password)
    request.session.clear()
    request.session["uid"] = user["id"]
    return {"username": user["username"]}


@app.post("/api/auth/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/api/me")
def me(user=Depends(current_user)):
    return {"username": user["username"], "dashboards": service.dashboards(user["id"])}


@app.post("/api/embed/token")
def embed_token(body: TokenBody, user=Depends(current_user)):
    """The guest embed calls this whenever it needs a (new) token. Login and ownership are checked every time."""
    entity_id = body.entityId
    if isinstance(entity_id, str) and entity_id.isdigit():
        entity_id = int(entity_id)
    return {"jwt": service.embed_token(user["id"], body.entityType, entity_id)}


@app.post("/api/dashboards/{dashboard_id}/chat")
def chat(dashboard_id: int, body: ChatBody, user=Depends(current_user)):
    return service.chat(user["id"], dashboard_id, body.message, agent)


@app.get("/api/dashboards/{dashboard_id}/charts")
def charts(dashboard_id: int, user=Depends(current_user)):
    return service.charts(user["id"], dashboard_id)


@app.get("/api/dashboards/{dashboard_id}/filters")
def filters(dashboard_id: int, user=Depends(current_user)):
    return service.filters(user["id"], dashboard_id)


@app.get("/api/dashboards/{dashboard_id}/messages")
def messages(dashboard_id: int, user=Depends(current_user)):
    return service.messages(user["id"], dashboard_id)


@app.get("/api/dashboards/{dashboard_id}/history")
def history(dashboard_id: int, user=Depends(current_user)):
    return service.history(user["id"], dashboard_id)


@app.post("/api/proposals/{proposal_id}/approve")
def approve(proposal_id: str, user=Depends(current_user)):
    return public(service.approve(user["id"], proposal_id))


@app.post("/api/proposals/{proposal_id}/reject")
def reject(proposal_id: str, user=Depends(current_user)):
    return public(service.reject(user["id"], proposal_id))


@app.post("/api/proposals/{proposal_id}/undo")
def undo(proposal_id: str, user=Depends(current_user)):
    return public(service.undo(user["id"], proposal_id))


@app.post("/api/dev/propose")
def dev_propose(body: DevProposeBody, user=Depends(current_user)):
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
def index():
    return FileResponse(FRONTEND / "index.html")
