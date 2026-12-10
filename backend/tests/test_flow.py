"""Tests for the product rules, using a fake Metabase. Run:  python tests/test_flow.py
No web server, no real Metabase and no Gemini needed."""

import os
import sys
import tempfile
import time

os.environ.setdefault("METABASE_SECRET", "test-secret-test-secret-test-secret-32")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import jwt  # noqa: E402

from app.core import security  # noqa: E402
from app.db import store as store_mod  # noqa: E402
from app.db import tables as db  # noqa: E402
from app.db.store import Store  # noqa: E402
from app.integrations import metabase as m  # noqa: E402
from app.services.service import Service, ServiceError  # noqa: E402

# ---------------- fake Metabase ----------------
cards = {
    40: {"id": 40, "name": "Total Revenue", "display": "scalar", "description": None, "visualization_settings": {}},
    41: {
        "id": 41,
        "name": "Monthly Revenue Trend",
        "display": "bar",
        "description": None,
        "visualization_settings": {"x": 1},
    },
    42: {
        "id": 42,
        "name": "Sales by Payment Mode",
        "display": "pie",
        "description": None,
        "visualization_settings": {},
    },
    60: {"id": 60, "name": "Marketing Spend", "display": "bar", "description": None, "visualization_settings": {}},
}
dash_cards = {4: [40, 41, 42], 6: [60]}
embedding_calls = []
nxt = [100]


def fake(method, path, **kw):
    p = path.strip("/").split("/")
    if p[1] == "dashboard":
        did = int(p[2])
        if method == "GET":
            return {
                "id": did,
                "parameters": [{"slug": "city"}],
                "dashcards": [{"card": dict(cards[c])} for c in dash_cards[did]] + [{"card": None}],
            }
        embedding_calls.append(("dashboard", did, kw["json"]))
        return {}
    cid = int(p[2]) if len(p) > 2 else None
    if method == "GET":
        return dict(cards[cid])
    if method == "PUT":
        embedding_calls.append(("card", cid, kw["json"]))
        cards[cid].update({k: v for k, v in kw["json"].items() if k not in ("enable_embedding", "embedding_params")})
        return {}
    if method == "POST":
        c = dict(cards[cid])
        c["id"] = nxt[0]
        nxt[0] += 1
        cards[c["id"]] = c
        return c
    if method == "DELETE":
        del cards[cid]
        return {}


m.mb = fake


def expect(status, fn, *a, **k):
    try:
        fn(*a, **k)
    except ServiceError as e:
        assert e.status == status, f"expected {status}, got {e.status}: {e.message}"
        return e
    raise AssertionError(f"expected ServiceError {status}")


def main():
    store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
    svc = Service(store)
    alice = store.create_user("alice", security.hash_password("alice-pw"))
    bob = store.create_user("bob", security.hash_password("bob-pw"))
    store.add_dashboard(alice, 4, "Sales Overview")
    store.add_dashboard(bob, 6, "Marketing Overview")

    # login
    assert svc.login("alice", "alice-pw")["id"] == alice
    expect(401, svc.login, "alice", "wrong")
    expect(401, svc.login, "nobody", "x")
    for _ in range(5):
        expect(401, svc.login, "bob", "bad")
    expect(429, svc.login, "bob", "bob-pw")
    assert (
        "pbkdf2" in store.get_user(alice)["password_hash"] and "alice-pw" not in store.get_user(alice)["password_hash"]
    )
    print("1 login, wrong password, lockout, hashed passwords ok")

    # ownership + embed tokens
    assert [d["id"] for d in svc.dashboards(alice)] == [4]
    expect(403, svc.embed_token, alice, "dashboard", 6)
    expect(403, svc.embed_token, alice, "question", 60)  # bob's chart
    expect(400, svc.embed_token, alice, "dashboard", "4")
    expect(400, svc.embed_token, alice, "video", 4)
    tok = svc.embed_token(alice, "dashboard", 4)
    payload = jwt.decode(tok, os.environ["METABASE_SECRET"], algorithms=["HS256"])
    assert payload["resource"] == {"dashboard": 4} and payload["exp"] > time.time()
    assert ("dashboard", 4, {"enable_embedding": True, "embedding_params": {"city": "enabled"}}) in embedding_calls
    assert svc.embed_token(alice, "question", 41)
    print("2 ownership rules and signed tokens ok (filters published from the dashboard's own parameters)")

    # propose: validation
    expect(403, svc.propose, alice, 6, 60, "display", "line")  # not her dashboard
    expect(400, svc.propose, alice, 4, 60, "display", "line")  # chart not on that dashboard
    expect(400, svc.propose, alice, 4, 41, "query", "x")
    expect(400, svc.propose, alice, 4, 41, "display", "banana")
    expect(400, svc.propose, alice, 4, 41, "display", "bar")  # already bar
    assert cards[41]["display"] == "bar"
    print("3 invalid proposals refused, live chart untouched")

    # propose -> preview draft; second proposal supersedes first
    p1 = svc.propose(alice, 4, 41, "display", "area", "make it area")
    assert cards[41]["display"] == "bar" and cards[p1["draft_id"]]["display"] == "area"
    assert p1["draft_id"] in store.pending_draft_ids(alice) and svc.embed_token(alice, "question", p1["draft_id"])
    expect(403, svc.embed_token, bob, "question", p1["draft_id"])  # other users cannot see her draft
    d1 = p1["draft_id"]
    p2 = svc.propose(alice, 4, 41, "name", "Revenue by month")
    assert d1 not in cards and store.get_proposal(p1["id"])["status"] == "superseded"
    assert len(store.pending_for(alice, 4)) == 1
    print("4 preview draft built; older pending proposal superseded and its draft deleted")

    # reject
    svc.reject(alice, p2["id"])
    d2 = p2["draft_id"]
    assert d2 not in cards and store.get_proposal(p2["id"])["draft_id"] is None
    assert store.get_proposal(p2["id"])["status"] == "rejected" and cards[41]["name"] == "Monthly Revenue Trend"
    expect(409, svc.reject, alice, p2["id"])
    expect(404, svc.reject, bob, p1["id"])
    print("5 reject deletes draft, cannot be repeated, other users cannot touch it")

    # approve -> backup -> applied -> undo
    p3 = svc.propose(alice, 4, 41, "display", "area")
    expect(404, svc.approve, bob, p3["id"])
    svc.approve(alice, p3["id"])
    saved = store.get_proposal(p3["id"])
    assert cards[41]["display"] == "area" and saved["status"] == "applied" and saved["draft_id"] is None
    assert saved["before_state"]["display"] == "bar" and saved["before_state"]["visualization_settings"] == {"x": 1}
    (b,) = store.backups_for(p3["id"])
    assert b["name"] == "chart_41" and b["state"]["display"] == "bar"
    expect(409, svc.approve, alice, p3["id"])
    svc.undo(alice, p3["id"])
    assert cards[41]["display"] == "bar" and store.get_proposal(p3["id"])["status"] == "undone"
    expect(409, svc.undo, alice, p3["id"])
    print("6 approve applies with backup, undo restores, repeats refused")

    # stale: chart changed by someone else between proposal and approval
    p4 = svc.propose(alice, 4, 41, "name", "Revenue by month")
    cards[41]["name"] = "Edited by a colleague"
    expect(409, svc.approve, alice, p4["id"])
    assert cards[41]["name"] == "Edited by a colleague" and store.get_proposal(p4["id"])["status"] == "stale"
    assert store.get_proposal(p4["id"])["draft_id"] is None and p4["draft_id"] not in cards
    print("7 stale chart: nothing overwritten, draft removed")

    # undo refused if chart changed again after approval
    cards[41]["name"] = "Monthly Revenue Trend"
    p5 = svc.propose(alice, 4, 41, "name", "Sales trend")
    svc.approve(alice, p5["id"])
    cards[41]["name"] = "Someone else edited again"
    expect(409, svc.undo, alice, p5["id"])
    assert cards[41]["name"] == "Someone else edited again"
    print("8 undo refuses to overwrite newer edits")

    # cleanup of abandoned drafts
    cards[41]["name"] = "Monthly Revenue Trend"
    p6 = svc.propose(alice, 4, 41, "display", "line")
    d6 = p6["draft_id"]
    with store.engine.begin() as c:  # make it look 2 hours old
        c.execute(
            db.change_proposals.update()
            .where(db.change_proposals.c.id == p6["id"])
            .values(created_at=store_mod._dt(time.time() - 7200))
        )
    assert svc.cleanup(60) == 1 and d6 not in cards and store.get_proposal(p6["id"])["status"] == "expired"
    assert svc.cleanup(60) == 0
    print("9 abandoned drafts expire and are deleted")

    # preview failure leaves no draft and no proposal
    before = set(cards)
    real = m.update_card

    def boom(cid, fields):
        if fields.get("display") == "funnel":
            raise m.MetabaseError("boom")
        return real(cid, fields)

    m.update_card = boom
    expect(502, svc.propose, alice, 4, 41, "display", "funnel")
    m.update_card = real
    assert set(cards) == before and not store.pending_for(alice, 4)
    print("10 failed preview leaves no stray draft")

    # chat + history
    from app.ai import agent

    out = svc.chat(alice, 4, "hello", agent)
    assert out["proposal"] is None and [x["role"] for x in store.messages(alice, 4)] == ["user", "assistant"]
    expect(400, svc.chat, alice, 4, "   ", agent)
    expect(403, svc.chat, alice, 6, "hi", agent)
    assert len(svc.history(alice, 4)) >= 5
    assert [c["id"] for c in svc.charts(alice, 4)] == [40, 41, 42]
    expect(403, svc.charts, alice, 6)
    assert [x["role"] for x in svc.messages(alice, 4)][:2] == ["user", "assistant"]
    expect(403, svc.messages, alice, 6)
    print("11 chat saved, empty/foreign requests refused, history listed")
    print("\nALL TESTS PASSED")


if __name__ == "__main__":
    main()
