"""The app database: migrations, audit events, agent traces, backups, limits that survive a restart, disabled users.

Runs on SQLite. With  python -m pytest --pg  every test here also runs on Postgres, in the empty database
assistant_app_test (same login as DATABASE_URL in .env; its tables are dropped afterwards).
"""

import os
import time
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext

from app.ai import agent as A
from app.ai.agent import Agent, Turn
from app.db import tables as db
from app.db.store import Store, make_engine
from app.services import service as S
from app.services.service import Service
from tests.helpers import FakeModel, call, expect

BACKEND = Path(__file__).resolve().parent.parent


def postgres_url():
    from dotenv import dotenv_values

    # only the database address: loading all of .env would leak settings (CONTEXT_VERSION, the Gemini key) into tests
    base = os.environ.get("DATABASE_URL") or dotenv_values(BACKEND / ".env").get("DATABASE_URL") or ""
    if not base.startswith("postgresql"):
        pytest.fail("--pg needs a Postgres DATABASE_URL (in .env or the environment)")
    return base.rsplit("/", 1)[0] + "/assistant_app_test"


def drop_all(url):
    eng = make_engine(url)
    db.metadata.drop_all(eng)
    with eng.begin() as c:
        c.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    eng.dispose()


def migrate(url):
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    cfg.attributes["url"] = url
    command.upgrade(cfg, "head")


@pytest.fixture(params=["sqlite", "postgres"])
def db_url(request, tmp_path):
    """An empty database brought up to date by the migrations."""
    if request.param == "sqlite":
        url = "sqlite:///" + str(tmp_path / "h.db").replace("\\", "/")
    else:
        if not request.config.getoption("--pg"):
            pytest.skip("Postgres tests run only with --pg")
        url = postgres_url()
        drop_all(url)
    migrate(url)
    yield url
    if request.param == "postgres":
        drop_all(url)


# these tests run on the database made by the migrations, so they replace the usual SQLite store
@pytest.fixture
def store(db_url):
    s = Store(db_url)
    yield s
    s.engine.dispose()


def test_migrations_build_exactly_the_tables_in_tables_py(db_url):
    eng = make_engine(db_url)
    with eng.connect() as c:
        diff = compare_metadata(MigrationContext.configure(c), db.metadata)
    eng.dispose()
    assert not diff, f"migrations and app/db/tables.py differ: {diff}"


def test_a_metabase_user_keeps_one_row_and_a_new_email_follows(store):
    first = store.sign_in_user(101, "Alice@Example.test")
    assert first["username"] == "alice@example.test"
    assert store.sign_in_user(101, "alice.new@example.test")["id"] == first["id"]  # email changed in Metabase
    again = store.sign_in_user(201, "alice.new@example.test")  # the account was re-created in Metabase
    assert again["id"] != first["id"] and store.get_user(first["id"])["disabled"]  # the old row is set aside


def test_logins_are_audited_and_the_lockout_survives_a_restart(svc, store, access, metabase_accounts, bob):
    svc.login("alice@example.test", "alice-pw")
    for _ in range(S.LOGIN_LIMIT):
        expect(401, svc.login, "bob@example.test", "wrong")
    expect(429, Service(store, access).login, "bob@example.test", "bob-pw")  # a new Service = the app restarted
    actions = [e["action"] for e in store.audit_events()]
    assert actions[0] == "login_locked" and actions.count("login_failed") == S.LOGIN_LIMIT and "login_ok" in actions
    store.rate_clear("login_fail", "bob@example.test")
    svc.login("bob@example.test", "bob-pw")


def test_a_user_blocked_here_cannot_sign_in_and_their_metabase_session_is_ended(svc, store, metabase_accounts, bob):
    store.set_disabled(bob)
    assert "blocked" in expect(403, svc.login, "bob@example.test", "bob-pw")
    assert not metabase_accounts  # the session Metabase gave was ended at once
    store.set_disabled(bob, False)
    svc.login("bob@example.test", "bob-pw")


def test_proposal_lifecycle_is_audited_and_the_backup_is_in_the_database(svc, store, sales, alice):
    p = svc.propose(alice, 4, 41, "display", "area", "make it area")
    svc.approve(alice, p["id"])
    (b,) = store.backups_for(p["id"])
    assert b["name"] == "chart_41" and b["state"]["display"] == "bar" and abs(b["created_at"] - time.time()) < 120
    svc.undo(alice, p["id"])
    p2 = svc.propose(alice, 4, 41, "name", "Trend")
    svc.reject(alice, p2["id"])
    trail = [
        (e["action"], e["proposal_id"])
        for e in reversed(store.audit_events(alice))
        if e["proposal_id"] in (p["id"], p2["id"])
    ]
    assert trail == [
        ("proposed", p["id"]),
        ("approved", p["id"]),
        ("undone", p["id"]),
        ("proposed", p2["id"]),
        ("rejected", p2["id"]),
    ], trail
    saved = store.get_proposal(p["id"])
    assert saved["status"] == "undone" and saved["before_state"]["display"] == "bar"
    assert saved["decided_at"] >= saved["created_at"]


@pytest.fixture
def gemini_set_up(monkeypatch):
    """Pretend Gemini is configured; each test still gives the agent a scripted FakeModel."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")


def test_every_chat_turn_leaves_a_trace(svc, store, sales, alice, gemini_set_up, monkeypatch):
    script = [
        call("get_chart", chart_id=41),
        call("propose_change", chart_id=41, field="description", new_value="Monthly revenue"),
    ]
    monkeypatch.setattr(A, "_agent", Agent(FakeModel(script)))
    svc.chat(alice, 4, "add a description", A)
    monkeypatch.setattr(A, "_agent", Agent(FakeModel([Turn(text="Which chart?")])))
    svc.chat(alice, 4, "change it", A)

    class Boom:
        def start(self, *a):
            raise RuntimeError("quota exceeded")

    monkeypatch.setattr(A, "_agent", Agent(Boom()))
    svc.chat(alice, 4, "hello", A)
    t_err, t_answer, t_prop = store.traces(3)
    assert t_prop["outcome"] == "proposal" and t_prop["proposal_id"] and t_prop["model"] == "gemini/test-model"
    assert [s["tool"] for s in t_prop["steps"]] == ["get_chart", "propose_change"] and t_prop["latency_ms"] >= 0
    assert t_prop["context_version"] == "v1" and t_prop["model_calls"] == 2 and t_answer["model_calls"] == 1
    assert t_answer["outcome"] == "answer" and t_answer["reply"] == "Which chart?"
    assert t_err["outcome"] == "error" and "quota" in t_err["error"] and "unavailable" in t_err["reply"]


def test_chat_limit_survives_a_restart_and_times_and_counters_are_kept_right(
    svc, store, sales, alice, gemini_set_up, monkeypatch
):
    monkeypatch.setattr(A, "_agent", Agent(FakeModel([Turn(text="ok")] * 100)))
    svc.chat(alice, 4, "first message", A)
    for _ in range(S.CHAT_LIMIT - 1):
        svc.chat(alice, 4, "again", A)
    expect(429, Service(store, svc.access).chat, alice, 4, "one more", A)  # a new Service = the app restarted
    msgs = store.messages(alice, 4, 500)
    assert msgs[0]["content"] == "first message" and all(abs(x["created_at"] - time.time()) < 300 for x in msgs)
    assert store.rate_prune(older_than_seconds=0) > 0
