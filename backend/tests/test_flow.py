"""Product rules for chart changes: login, ownership, preview, approve, reject, undo, stale checks, cleanup."""

import os
import time

import jwt

from app.ai import agent
from app.db import store as store_mod
from app.db import tables as db
from app.integrations import metabase as m
from tests.helpers import expect


def test_login_wrong_password_lockout_and_hashed_passwords(svc, store, alice, bob):
    assert svc.login("alice", "alice-pw")["id"] == alice
    expect(401, svc.login, "alice", "wrong")
    expect(401, svc.login, "nobody", "x")
    for _ in range(5):
        expect(401, svc.login, "bob", "bad")
    expect(429, svc.login, "bob", "bob-pw")
    stored = store.get_user(alice)["password_hash"]
    assert "pbkdf2" in stored and "alice-pw" not in stored


def test_ownership_rules_and_signed_embed_tokens(svc, sales, alice, bob):
    assert [d["id"] for d in svc.dashboards(alice)] == [4]
    expect(403, svc.embed_token, alice, "dashboard", 6)
    expect(403, svc.embed_token, alice, "question", 60)  # bob's chart
    expect(400, svc.embed_token, alice, "dashboard", "4")
    expect(400, svc.embed_token, alice, "video", 4)
    tok = svc.embed_token(alice, "dashboard", 4)
    payload = jwt.decode(tok, os.environ["METABASE_SECRET"], algorithms=["HS256"])
    assert payload["resource"] == {"dashboard": 4} and payload["exp"] > time.time()
    # filters are published from the dashboard's own parameters
    assert (
        "dashboard",
        4,
        {"enable_embedding": True, "embedding_params": {"city": "enabled"}},
    ) in sales.embedding_calls
    assert svc.embed_token(alice, "question", 41)


def test_invalid_proposals_are_refused_and_live_chart_untouched(svc, sales, alice, bob):
    expect(403, svc.propose, alice, 6, 60, "display", "line")  # not her dashboard
    expect(400, svc.propose, alice, 4, 60, "display", "line")  # chart not on that dashboard
    expect(400, svc.propose, alice, 4, 41, "query", "x")
    expect(400, svc.propose, alice, 4, 41, "display", "banana")
    expect(400, svc.propose, alice, 4, 41, "display", "bar")  # already bar
    assert sales.cards[41]["display"] == "bar"


def test_preview_builds_draft_and_newer_proposal_supersedes_older(svc, store, sales, alice, bob):
    p1 = svc.propose(alice, 4, 41, "display", "area", "make it area")
    assert sales.cards[41]["display"] == "bar" and sales.cards[p1["draft_id"]]["display"] == "area"
    assert p1["draft_id"] in store.pending_draft_ids(alice) and svc.embed_token(alice, "question", p1["draft_id"])
    expect(403, svc.embed_token, bob, "question", p1["draft_id"])  # other users cannot see her draft
    svc.propose(alice, 4, 41, "name", "Revenue by month")
    assert p1["draft_id"] not in sales.cards and store.get_proposal(p1["id"])["status"] == "superseded"
    assert len(store.pending_for(alice, 4)) == 1


def test_reject_deletes_draft_cannot_repeat_and_others_cannot_touch(svc, store, sales, alice, bob):
    p1 = svc.propose(alice, 4, 41, "display", "area")
    p2 = svc.propose(alice, 4, 41, "name", "Revenue by month")
    svc.reject(alice, p2["id"])
    assert p2["draft_id"] not in sales.cards and store.get_proposal(p2["id"])["draft_id"] is None
    assert store.get_proposal(p2["id"])["status"] == "rejected" and sales.cards[41]["name"] == "Monthly Revenue Trend"
    expect(409, svc.reject, alice, p2["id"])
    expect(404, svc.reject, bob, p1["id"])


def test_approve_saves_backup_and_undo_restores(svc, store, sales, alice, bob):
    p = svc.propose(alice, 4, 41, "display", "area")
    expect(404, svc.approve, bob, p["id"])
    svc.approve(alice, p["id"])
    saved = store.get_proposal(p["id"])
    assert sales.cards[41]["display"] == "area" and saved["status"] == "applied" and saved["draft_id"] is None
    assert saved["before_state"]["display"] == "bar" and saved["before_state"]["visualization_settings"] == {"x": 1}
    (b,) = store.backups_for(p["id"])
    assert b["name"] == "chart_41" and b["state"]["display"] == "bar"
    expect(409, svc.approve, alice, p["id"])
    svc.undo(alice, p["id"])
    assert sales.cards[41]["display"] == "bar" and store.get_proposal(p["id"])["status"] == "undone"
    expect(409, svc.undo, alice, p["id"])


def test_stale_chart_is_not_overwritten(svc, store, sales, alice):
    p = svc.propose(alice, 4, 41, "name", "Revenue by month")
    sales.cards[41]["name"] = "Edited by a colleague"
    expect(409, svc.approve, alice, p["id"])
    assert sales.cards[41]["name"] == "Edited by a colleague" and store.get_proposal(p["id"])["status"] == "stale"
    assert store.get_proposal(p["id"])["draft_id"] is None and p["draft_id"] not in sales.cards


def test_undo_refuses_to_overwrite_newer_edits(svc, sales, alice):
    p = svc.propose(alice, 4, 41, "name", "Sales trend")
    svc.approve(alice, p["id"])
    sales.cards[41]["name"] = "Someone else edited again"
    expect(409, svc.undo, alice, p["id"])
    assert sales.cards[41]["name"] == "Someone else edited again"


def test_abandoned_drafts_expire_and_are_deleted(svc, store, sales, alice):
    p = svc.propose(alice, 4, 41, "display", "line")
    with store.engine.begin() as c:  # make it look 2 hours old
        c.execute(
            db.change_proposals.update()
            .where(db.change_proposals.c.id == p["id"])
            .values(created_at=store_mod._dt(time.time() - 7200))
        )
    assert svc.cleanup(60) == 1 and p["draft_id"] not in sales.cards
    assert store.get_proposal(p["id"])["status"] == "expired"
    assert svc.cleanup(60) == 0


def test_failed_preview_leaves_no_stray_draft(svc, store, sales, alice, monkeypatch):
    before = set(sales.cards)
    real = m.update_card

    def boom(cid, fields):
        if fields.get("display") == "funnel":
            raise m.MetabaseError("boom")
        return real(cid, fields)

    monkeypatch.setattr(m, "update_card", boom)
    expect(502, svc.propose, alice, 4, 41, "display", "funnel")
    assert set(sales.cards) == before and not store.pending_for(alice, 4)


def test_chat_is_saved_and_foreign_or_empty_requests_refused(svc, store, sales, alice, bob):
    for value in ("area", "line", "pie", "row", "scatter"):  # some history to list
        p = svc.propose(alice, 4, 41, "display", value)
    svc.reject(alice, p["id"])
    out = svc.chat(alice, 4, "hello", agent)  # Gemini is not configured in tests: a polite reply
    assert out["proposal"] is None and [x["role"] for x in store.messages(alice, 4)] == ["user", "assistant"]
    expect(400, svc.chat, alice, 4, "   ", agent)
    expect(403, svc.chat, alice, 6, "hi", agent)
    assert len(svc.history(alice, 4)) >= 5
    assert [c["id"] for c in svc.charts(alice, 4)] == [40, 41, 42]
    expect(403, svc.charts, alice, 6)
    assert [x["role"] for x in svc.messages(alice, 4)][:2] == ["user", "assistant"]
    expect(403, svc.messages, alice, 6)


def test_dashboards_deleted_or_trashed_in_metabase_disappear(svc, store, sales, alice):
    store.add_dashboard(alice, 7, "Gone for good")
    store.add_dashboard(alice, 8, "In the trash")
    sales.dashboards[8] = {"id": 8, "name": "In the trash", "archived": True, "parameters": [], "dashcards": []}
    assert [d["id"] for d in svc.visible_dashboards(alice)] == [4]
    assert {d["id"] for d in store.user_dashboards(alice)} == {4, 8}  # deleted: off the list; trashed: kept
    sales.dashboards[8]["archived"] = False  # restored from the trash
    assert {d["id"] for d in svc.visible_dashboards(alice)} == {4, 8}


def test_a_metabase_outage_hides_nothing(svc, store, sales, alice, monkeypatch):
    store.add_dashboard(alice, 7, "Unknown")

    def down(*a, **k):
        raise m.MetabaseError("GET /api/dashboard/ -> connection refused")

    monkeypatch.setattr(m, "mb", down)
    assert {d["id"] for d in svc.visible_dashboards(alice)} == {4, 7}
    assert {d["id"] for d in store.user_dashboards(alice)} == {4, 7}
