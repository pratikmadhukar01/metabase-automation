"""The app database: migrations, audit events, agent traces, backups, limits that survive a restart, disabled users.

python tests/test_store_history.py          on SQLite (no setup needed)
python tests/test_store_history.py --pg     also on Postgres: the empty database assistant_app_test
                                            (same login as DATABASE_URL in .env; its tables are dropped afterwards)
"""

import os
import sys
import tempfile
import time

os.environ.setdefault("METABASE_SECRET", "test-secret-test-secret-test-secret-32")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import test_flow  # noqa: F401  (importing it installs the fake Metabase)
from alembic import command  # noqa: E402
from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.config import Config  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from test_agent import FakeModel, call  # noqa: E402

from app.ai.agent import Agent, Turn  # noqa: E402
from app.core import security  # noqa: E402
from app.db import tables as db  # noqa: E402
from app.db.store import Store, make_engine  # noqa: E402
from app.services import service as S  # noqa: E402
from app.services.service import Service, ServiceError  # noqa: E402

BACKEND = os.path.join(os.path.dirname(__file__), "..")


def migrate(url):
    cfg = Config(os.path.join(BACKEND, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(BACKEND, "migrations"))
    cfg.attributes["url"] = url
    command.upgrade(cfg, "head")
    with make_engine(url).connect() as c:  # the migrations build exactly what db.py describes
        diff = compare_metadata(MigrationContext.configure(c), db.metadata)
    assert not diff, f"migrations and db.py differ: {diff}"


def expect(status, fn, *a, **k):
    try:
        fn(*a, **k)
    except ServiceError as e:
        assert e.status == status, f"expected {status}, got {e.status}: {e.message}"
        return
    raise AssertionError(f"expected ServiceError {status}")


def check(url, label):
    migrate(url)
    store = Store(url)
    svc = Service(store)
    alice = store.create_user("alice", security.hash_password("pw-a"))
    bob = store.create_user("bob", security.hash_password("pw-b"))
    store.add_dashboard(alice, 4, "Sales Overview")
    store.add_dashboard(alice, 4, "Sales Overview (renamed)")  # adding again updates the name
    store.add_dashboard(bob, 6, "Marketing Overview")
    assert store.user_dashboards(alice) == [{"id": 4, "name": "Sales Overview (renamed)"}]
    print(f"[{label}] 1 migrations build exactly the tables in db.py; users and dashboards work")

    # login audit + lockout that survives a restart (a brand-new Service on the same database)
    svc.login("alice", "pw-a")
    for _ in range(S.LOGIN_LIMIT):
        expect(401, svc.login, "bob", "wrong")
    expect(429, Service(store).login, "bob", "pw-b")  # new Service = app restarted
    actions = [e["action"] for e in store.audit_events()]
    assert actions[0] == "login_locked" and actions.count("login_failed") == S.LOGIN_LIMIT and "login_ok" in actions
    store.rate_clear("login_fail", "bob")
    svc.login("bob", "pw-b")
    print(f"[{label}] 2 login ok / failed / locked are audited; the lockout survives a restart")

    store.set_disabled(bob)
    expect(401, svc.login, "bob", "pw-b")
    store.set_disabled(bob, False)
    print(f"[{label}] 3 a disabled user cannot log in")

    # proposal lifecycle is audited, the backup is saved before the change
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
    assert (
        saved["status"] == "undone"
        and saved["before_state"]["display"] == "bar"
        and saved["decided_at"] >= saved["created_at"]
    )
    print(f"[{label}] 4 proposed / approved / undone / rejected are audited; backup saved in the database")

    # chat: a trace per turn, the chat limit survives a restart
    from app.ai import agent as A

    A._agent = Agent(
        FakeModel(
            [
                call("get_chart", chart_id=41),
                call("propose_change", chart_id=41, field="description", new_value="Monthly revenue"),
            ]
        )
    )
    os.environ["GEMINI_API_KEY"], os.environ["GEMINI_MODEL"] = "k", "test-model"
    svc.chat(alice, 4, "add a description", A)
    A._agent = Agent(FakeModel([Turn(text="Which chart?")]))
    svc.chat(alice, 4, "change it", A)

    class Boom:
        def start(self, *a):
            raise RuntimeError("quota exceeded")

    A._agent = Agent(Boom())
    svc.chat(alice, 4, "hello", A)
    t_err, t_answer, t_prop = store.traces(3)
    assert t_prop["outcome"] == "proposal" and t_prop["proposal_id"] and t_prop["model"] == "test-model"
    assert [s["tool"] for s in t_prop["steps"]] == ["get_chart", "propose_change"] and t_prop["latency_ms"] >= 0
    assert t_prop["context_version"] == "v1" and t_prop["model_calls"] == 2 and t_answer["model_calls"] == 1
    assert t_answer["outcome"] == "answer" and t_answer["reply"] == "Which chart?"
    assert t_err["outcome"] == "error" and "quota" in t_err["error"] and "unavailable" in t_err["reply"]
    print(f"[{label}] 5 every chat turn leaves a trace: tools used, outcome, model, time, error")

    A._agent = Agent(FakeModel([Turn(text="ok")] * 100))
    for _ in range(S.CHAT_LIMIT - 3):
        svc.chat(alice, 4, "again", A)
    expect(429, Service(store).chat, alice, 4, "one more", A)
    print(f"[{label}] 6 the chat limit survives a restart")

    # times come back as Unix seconds; messages in order; old counters are pruned
    msgs = store.messages(alice, 4, 500)
    assert msgs[0]["content"] == "add a description" and all(abs(x["created_at"] - time.time()) < 300 for x in msgs)
    assert store.rate_prune(older_than_seconds=0) > 0
    print(f"[{label}] 7 times, message order and counter clean-up ok")


def drop_all(url):
    eng = make_engine(url)
    db.metadata.drop_all(eng)
    with eng.begin() as c:
        c.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")


def main():
    check("sqlite:///" + os.path.join(tempfile.mkdtemp(), "h.db").replace("\\", "/"), "sqlite")
    if "--pg" in sys.argv:
        from dotenv import load_dotenv

        load_dotenv(os.path.join(BACKEND, ".env"))
        base = os.environ.get("DATABASE_URL", "")
        if not base.startswith("postgresql"):
            raise SystemExit("--pg needs a Postgres DATABASE_URL in .env")
        url = base.rsplit("/", 1)[0] + "/assistant_app_test"
        drop_all(url)
        try:
            check(url, "postgres")
        finally:
            drop_all(url)
    print("\nALL STORE / HISTORY TESTS PASSED")


if __name__ == "__main__":
    main()
