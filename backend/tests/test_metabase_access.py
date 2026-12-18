"""Sign in with Metabase, and Metabase decides who may see and change what (nothing is assigned in the app).
View-only users can ask and copy, never change; access lost between preview and Approve or Undo is refused; the
web layer calls Metabase with the signed-in user's own session."""

import importlib
import sys

import pytest

from app.ai.agent import Turn
from app.core import config
from app.integrations import metabase as m
from app.services.access import MetabaseAccess
from tests import fakes
from tests.helpers import expect, run_agent


# ---------------------------------------------------------------- view only, no access, access lost
def test_view_only_can_open_and_ask_but_not_change(svc, sales, alice, access):
    access.grant(alice, 4, "Sales Overview", level="read")
    assert [c["id"] for c in svc.charts(alice, 4)] == [40, 41, 42]
    msg = expect(403, svc.propose, alice, 4, 41, "display", "line")
    assert "view this dashboard but not change it" in msg and "own collection" in msg
    expect(403, svc.propose_tool, alice, 4, "propose_add_tab", {"name": "Trends"})
    assert not sales.writes


def test_view_only_can_copy_the_dashboard_into_their_own_collection(svc, sales, alice, access, monkeypatch):
    access.grant(alice, 4, "Sales Overview", level="read")
    monkeypatch.setattr(access, "home_collection", lambda user_id: 77)
    where = []
    real = m.copy_dashboard
    monkeypatch.setattr(m, "copy_dashboard", lambda *a, **k: where.append(k.get("collection_id")) or real(*a, **k))
    p = svc.propose_duplicate_dashboard(alice, 4, "My copy", "copy it for me")
    assert where == [77] and p["collection_id"] == 77
    svc.approve(alice, p["id"])
    assert access.level(alice, p["new_dashboard_id"]) == "write"  # theirs to change


def test_a_copy_by_an_editor_stays_in_the_same_collection(svc, sales, alice, monkeypatch):
    where = []
    real = m.copy_dashboard
    monkeypatch.setattr(m, "copy_dashboard", lambda *a, **k: where.append(k.get("collection_id")) or real(*a, **k))
    svc.propose_duplicate_dashboard(alice, 4, "Copy", "copy")
    assert where == [sales.dashboards[4].get("collection_id")]


def test_no_access_at_all(svc, sales, alice, bob):
    for call in (svc.charts, svc.filters, svc.messages, svc.history, svc.suggestions):
        expect(403, call, bob, 4)
    expect(403, svc.embed_token, bob, "dashboard", 4)
    expect(403, svc.embed_token, bob, "question", 41)
    assert svc.embed_token(alice, "question", 41)  # a chart on her dashboard


def test_access_lost_after_the_preview_refuses_approve_and_keeps_it_pending(svc, sales, alice, access, store):
    p = svc.propose(alice, 4, 41, "display", "line")
    access.grant(alice, 4, "Sales Overview", level="read")  # an admin made it view-only in Metabase meanwhile
    expect(403, svc.approve, alice, p["id"])
    assert sales.cards[41]["display"] == "bar" and store.get_proposal(p["id"])["status"] == "pending"
    access.revoke(alice, 4)
    expect(403, svc.approve, alice, p["id"])


def test_undo_needs_edit_access_now(svc, sales, alice, access):
    p = svc.propose(alice, 4, 41, "display", "line")
    svc.approve(alice, p["id"])
    access.grant(alice, 4, "Sales Overview", level="read")
    expect(403, svc.undo, alice, p["id"])
    assert sales.cards[41]["display"] == "line"


def test_gemini_is_told_the_dashboard_is_view_only(svc, alice, store, monkeypatch):
    from app.ai import contexts
    from evals import fake_metabase as F

    monkeypatch.setattr(m, "mb", F.fake)
    F.reset()
    F.dashboards[4]["can_write"] = False  # what Metabase says to a view-only user
    store.add_message(alice, 4, "user", "hi")
    assert "may only VIEW this dashboard" in contexts.build("v3", svc, alice, 4, svc.context(alice, [4])).system
    F.dashboards[4]["can_write"] = True
    assert "may only VIEW" not in contexts.build("v3", svc, alice, 4, svc.context(alice, [4])).system
    F.reset()


# ---------------------------------------------------------------- MetabaseAccess: answers come from Metabase
@pytest.fixture
def as_metabase(monkeypatch):
    """A pretend Metabase that answers by the session in use: alice's session may change 4, view 5, not see 6."""
    calls = []
    rights = {"tok-alice": {4: True, 5: False}}

    def mb(method, path, **kw):
        token = m._session.get()
        calls.append((method, path, token))
        mine = rights.get(token or "", {})
        if path == "/api/search":
            rows = [{"id": d, "name": f"D{d}", "model": "dashboard", "can_write": w, "collection": {"id": 9}}
                    for d, w in mine.items()]  # fmt: skip
            return {"total": len(rows), "data": rows}
        if path.startswith("/api/dashboard/"):
            did = int(path.rsplit("/", 1)[1])
            if did not in mine:
                raise m.MetabaseError(f"GET {path} -> HTTP 403: You don't have permissions to do that.")
            return {"id": did, "can_write": mine[did], "dashcards": []}
        if path == "/api/user/current":
            return {"id": 101, "email": "alice@example.test", "personal_collection_id": 36}
        raise AssertionError(path)

    monkeypatch.setattr(m, "mb", mb)
    return calls


def test_metabase_access_asks_with_the_users_own_session(as_metabase):
    acc = MetabaseAccess()
    with m.as_user("tok-alice", 7):
        assert [(d["id"], d["can_write"]) for d in acc.dashboards(7)] == [(4, True), (5, False)]
        assert acc.level(7, 4) == "write" and acc.level(7, 5) == "read" and acc.level(7, 6) is None
        assert acc.home_collection(7) == 36
    assert {token for _, _, token in as_metabase} == {"tok-alice"}  # never the app's key


def test_metabase_access_refuses_without_the_users_session(as_metabase):
    from app.services.access import NotSignedIn

    acc = MetabaseAccess()
    with pytest.raises(NotSignedIn):
        acc.level(7, 4)  # no session at all (the app's key must never answer for a user)
    with m.as_user("tok-alice", 7), pytest.raises(NotSignedIn):
        acc.level(8, 4)  # someone else's session


def test_turning_embedding_on_uses_the_apps_key(monkeypatch):
    seen = []
    monkeypatch.setattr(m, "mb", lambda method, path, **kw: seen.append(m._session.get()))
    with m.as_user("tok-alice", 7):
        m.publish("card", 41)
    assert seen == [None]


def test_a_401_from_metabase_ends_the_session(monkeypatch):
    class R:
        status_code, text = 401, "Unauthenticated"

    monkeypatch.setattr(m.requests, "request", lambda *a, **k: R())
    with m.as_user("tok-old", 7), pytest.raises(m.SessionEnded):
        m.get_dashboard(4)
    with pytest.raises(m.MetabaseError):  # with the app's key a 401 is a setup problem, not a sign-in
        m.get_dashboard(4)


# ---------------------------------------------------------------- the web layer, end to end
@pytest.fixture
def web(tmp_path, monkeypatch, metabase_accounts):
    """The real app (routes, cookie, dependency) on a test database, Metabase pretend, access from Metabase."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SESSION_SECRET", "test-session-secret-test-session-secret")
    monkeypatch.setattr(config, "DATABASE_URL", str(tmp_path / "web.db"))
    sys.modules.pop("app.main", None)
    main = importlib.import_module("app.main")
    sales = fakes.use(monkeypatch, fakes.sales_metabase())
    seen = []

    def level(user_id, dashboard_id):  # MetabaseAccess, but the answer from the pretend Metabase above
        seen.append((m.session_owner(), m._session.get()))
        assert m.session_owner() == user_id
        return "write" if dashboard_id == 4 else None

    monkeypatch.setattr(main.service.access, "level", level)
    monkeypatch.setattr(
        main.service.access, "dashboards", lambda user_id: [{"id": 4, "name": "Sales Overview", "can_write": True}]
    )
    yield TestClient(main.app), main, sales, seen
    sys.modules.pop("app.main", None)


def test_sign_in_then_every_request_runs_as_that_user(web):
    client, main, sales, seen = web
    assert client.get("/api/me").status_code == 401
    assert client.post("/api/auth/login", json={"email": "alice@example.test", "password": "nope"}).status_code == 401
    r = client.post("/api/auth/login", json={"email": "alice@example.test", "password": "alice-pw"})
    assert r.status_code == 200 and r.json()["username"] == "alice@example.test"
    me = client.get("/api/me").json()
    assert me["dashboards"] == [{"id": 4, "name": "Sales Overview", "can_write": True}] and not me["is_admin"]
    assert client.get("/api/dashboards/4/charts").status_code == 200
    assert client.get("/api/dashboards/6/charts").status_code == 403
    uid = main.store.sign_in_user(101, "alice@example.test")["id"]
    assert seen and all(owner == uid and token.startswith("tok-") for owner, token in seen)  # her own session
    client.post("/api/auth/logout")
    assert client.get("/api/me").status_code == 401


def test_metabase_admins_are_admins_here(web):
    client, *_ = web
    client.post("/api/auth/login", json={"email": "admin@example.test", "password": "admin-pw"})
    assert client.get("/api/me").json()["is_admin"] is True


def test_an_ended_metabase_session_signs_the_user_out(web, monkeypatch):
    client, main, *_ = web
    client.post("/api/auth/login", json={"email": "alice@example.test", "password": "alice-pw"})

    def ended(user_id, dashboard_id):
        raise m.SessionEnded("ended")

    monkeypatch.setattr(main.service.access, "level", ended)
    r = client.get("/api/dashboards/4/charts")
    assert r.status_code == 401 and "sign in again" in r.json()["detail"]
    assert client.get("/api/me").status_code == 401  # the cookie was cleared


def test_a_chat_on_a_view_only_dashboard_still_answers(svc, sales, alice, access, store):
    access.grant(alice, 4, "Sales Overview", level="read")
    out, _ = run_agent(svc, store, alice, 4, [Turn(text="It shows sales.")], "what does this dashboard show?")
    assert out["reply"] == "It shows sales."


def test_view_only_with_no_collection_of_their_own_gets_a_clear_refusal(svc, sales, alice, access, monkeypatch):
    access.grant(alice, 4, "Sales Overview", level="read")
    monkeypatch.setattr(access, "home_collection", lambda user_id: None)
    assert "no collection of your own" in expect(403, svc.propose_duplicate_dashboard, alice, 4, "Copy", "copy")
    assert not sales.writes


def test_a_refusal_reaches_people_without_the_words_for_the_ai(web):
    """BUG-44: developer tools showed a tool's instructions to the AI ("propose_query still work") in the toast."""
    import asyncio

    from app.services.service import ServiceError

    _, main, *_ = web  # the app on a test database (CI has no real one)
    on_service_error = main.on_service_error

    text = (
        "Metabase does not let this user write SQL on Sales, so no SQL can be written or changed there. "
        "A Metabase admin can give access. Say so plainly. Charts built without SQL (propose_new_chart) still work."
    )
    out = asyncio.run(on_service_error(None, ServiceError(400, text))).body.decode()
    assert "admin can give access" in out and "propose_" not in out and "Say so" not in out


def test_the_preferences_list_and_remove_through_the_web(web):
    """Memory: the Preferences panel's two calls, signed in as the user."""
    client, main, *_ = web
    client.post("/api/auth/login", json={"email": "alice@example.test", "password": "alice-pw"})
    uid = main.store.sign_in_user(101, "alice@example.test")["id"]
    main.store.remember("dashboard", 4, 4, uid, "per_row", 3, "said", "chat")
    r = client.get("/api/dashboards/4/preferences")
    assert r.status_code == 200 and r.json()["dashboard"][0]["text"] == "3 charts per row"
    rid = r.json()["dashboard"][0]["id"]
    assert client.delete(f"/api/dashboards/4/preferences/{rid}").status_code == 200
    assert client.get("/api/dashboards/4/preferences").json()["dashboard"] == []
    assert client.get("/api/dashboards/6/preferences").status_code == 403


def test_the_plus_button_through_the_web(web):
    client, main, sales, _ = web
    client.post("/api/auth/login", json={"email": "alice@example.test", "password": "alice-pw"})
    r = client.post("/api/dashboards/4/new-dashboard", json={"name": "Review", "tabs": ["A", "B"]})
    assert r.status_code == 200 and r.json()["kind"] == "new_dashboard" and r.json()["status"] == "pending"
    assert client.post("/api/dashboards/4/new-dashboard", json={"name": ""}).status_code == 400
    assert client.post("/api/dashboards/6/new-dashboard", json={"name": "X"}).status_code == 403
