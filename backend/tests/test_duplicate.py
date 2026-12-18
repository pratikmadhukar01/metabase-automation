"""Duplicating a chart onto the dashboard and duplicating a whole dashboard; also through the Gemini loop."""

import copy

import pytest

from app.ai.agent import Turn
from app.integrations import metabase as m
from tests import fakes
from tests.helpers import call, expect, run_agent

BASE_CARDS, BASE_DASHBOARDS = {40, 41, 60}, {4, 6}


@pytest.fixture
def mb(monkeypatch):
    return fakes.use(
        monkeypatch,
        fakes.FakeMetabase(
            cards={
                40: fakes.card(40, "Revenue", "scalar"),
                41: fakes.card(41, "Trend", "bar"),
                60: fakes.card(60, "Other chart", "bar"),
            },
            dashboards={
                4: {
                    "id": 4,
                    "name": "Sales",
                    "parameters": [],
                    "dashcards": [fakes.dashcard(1, 40, 0, 0, 6, 4), fakes.dashcard(2, 41, 0, 6, 18, 6)],
                },
                6: {"id": 6, "name": "Other", "parameters": [], "dashcards": [fakes.dashcard(9, 60, 0, 0, 12, 4)]},
            },
        ),
    )


def nothing_left_behind(mb):
    return set(mb.cards) == BASE_CARDS and set(mb.dashboards) == BASE_DASHBOARDS


def test_duplicate_chart_preview_is_a_draft_dashboard_with_the_copy(svc, store, mb, alice, bob):
    live = copy.deepcopy(mb.dashboards[4]["dashcards"])
    p = svc.propose_duplicate_chart(alice, 4, 41, "Trend (line)", "line", "copy the trend as a line")
    new_card = store.get_proposal(p["id"])["new_card_id"]
    assert p["kind"] == "duplicate_chart" and mb.dashboards[4]["dashcards"] == live
    assert mb.cards[new_card]["name"] == "Trend (line)" and mb.cards[new_card]["display"] == "line"
    assert mb.cards[41]["display"] == "bar"
    assert new_card in mb.card_ids(p["draft_id"]) and 41 in mb.card_ids(p["draft_id"])
    bottom = max(x["row"] + x["size_y"] for x in mb.dashboards[4]["dashcards"])
    assert mb.place(p["draft_id"], new_card)[0] == bottom  # added at the bottom
    assert svc.embed_token(alice, "dashboard", p["draft_id"])
    expect(403, svc.embed_token, bob, "dashboard", p["draft_id"])


def test_reject_deletes_the_draft_dashboard_and_the_chart_copy(svc, mb, alice):
    p = svc.propose_duplicate_chart(alice, 4, 41, "Trend (line)", "line", "x")
    svc.reject(alice, p["id"])
    assert nothing_left_behind(mb)


def test_approve_puts_the_copy_live_with_backup_and_undo_removes_it(svc, store, mb, alice):
    p = svc.propose_duplicate_chart(alice, 4, 41)
    new_card = store.get_proposal(p["id"])["new_card_id"]
    assert mb.cards[new_card]["name"] == "Copy of Trend"
    svc.approve(alice, p["id"])
    assert new_card in mb.card_ids(4) and new_card in mb.cards and set(mb.dashboards) == BASE_DASHBOARDS
    assert [b["name"] for b in store.backups_for(p["id"])] == ["duplicate_chart_4"]
    svc.undo(alice, p["id"])
    assert mb.card_ids(4) == [40, 41] and new_card not in mb.cards


def test_changed_dashboard_blocks_approve_and_bad_requests_refused(svc, store, mb, alice, bob):
    p = svc.propose_duplicate_chart(alice, 4, 40)
    mb.dashboards[4]["dashcards"][0]["size_x"] = 8
    expect(409, svc.approve, alice, p["id"])
    assert store.get_proposal(p["id"])["status"] == "stale" and nothing_left_behind(mb)
    mb.dashboards[4]["dashcards"][0]["size_x"] = 6
    expect(400, svc.propose_duplicate_chart, alice, 4, 60)  # bob's chart
    expect(400, svc.propose_duplicate_chart, alice, 4, 41, None, "banana")
    expect(403, svc.propose_duplicate_chart, alice, 6, 60)
    w = svc.propose_duplicate_chart(alice, 4, 41, None, "scalar")
    svc.reject(alice, w["id"])


def test_duplicate_dashboard_preview_approve_and_undo(svc, mb, alice, bob):
    d = svc.propose_duplicate_dashboard(alice, 4, "Sales (my copy)", "copy dashboard")
    nd = d["draft_id"]
    assert d["kind"] == "duplicate_dashboard" and nd in mb.dashboards and mb.dashboards[nd]["name"] == "Sales (my copy)"
    assert set(mb.card_ids(nd)).isdisjoint({40, 41})  # its own chart copies
    names = sorted(mb.cards[c]["name"] for c in mb.card_ids(nd))  # BUG-02: never "Revenue - Duplicate"
    assert names == sorted(mb.cards[c]["name"] for c in mb.card_ids(4))
    assert [x["id"] for x in svc.dashboards(alice)] == [4]  # not assigned until approved
    assert svc.embed_token(alice, "dashboard", nd)
    out = svc.approve(alice, d["id"])
    assert sorted(x["id"] for x in svc.dashboards(alice)) == sorted([4, nd]) and svc.embed_token(alice, "dashboard", nd)
    expect(403, svc.embed_token, bob, "dashboard", nd)
    assert out["new_dashboard_id"] == nd and nd in mb.dashboards
    assert [x["id"] for x in svc.history(alice, nd)] == [d["id"]]  # BUG-22: its undo is on its own History too
    copy_cards = set(mb.card_ids(nd))
    svc.undo(alice, d["id"])
    assert nd not in mb.dashboards and not (copy_cards & set(mb.cards))
    assert [x["id"] for x in svc.dashboards(alice)] == [4]


def test_rejected_and_expired_dashboard_copies_are_deleted_with_their_charts(svc, mb, alice, bob):
    d = svc.propose_duplicate_dashboard(alice, 4)
    assert mb.dashboards[d["draft_id"]]["name"] == "Copy of Sales"
    svc.reject(alice, d["id"])
    svc.propose_duplicate_dashboard(alice, 4)  # left pending on purpose: cleanup removes it
    assert svc.cleanup(-1) == 1
    assert nothing_left_behind(mb)
    expect(403, svc.propose_duplicate_dashboard, alice, 6)


def test_failed_preview_leaves_no_chart_copy_or_draft(svc, mb, alice, monkeypatch):
    real = m.update_dashboard

    def boom(did, fields):
        if did not in (4, 6):
            raise m.MetabaseError("boom")
        return real(did, fields)

    monkeypatch.setattr(m, "update_dashboard", boom)
    expect(502, svc.propose_duplicate_chart, alice, 4, 41)
    assert nothing_left_behind(mb)


# ---- through the Gemini loop (scripted model)


def test_gemini_proposes_layout_duplicate_chart_and_duplicate_dashboard(svc, store, mb, alice):
    def run(script, message):
        return run_agent(svc, store, alice, 4, script, message)[0]

    out = run([call("propose_layout", chart_id=41, action="full_width")], "make the trend full width")
    assert out["proposal"]["kind"] == "layout" and "24 of 24" in out["proposal"]["new"]
    script = [call("propose_duplicate_chart", chart_id=41, new_title="Trend line", new_display="line")]
    out = run(script, "copy trend as a line")
    assert out["proposal"]["kind"] == "duplicate_chart" and out["proposal"]["draft_id"] in mb.dashboards
    out = run([call("propose_duplicate_dashboard", new_name="My copy")], "copy this dashboard")
    assert out["proposal"]["kind"] == "duplicate_dashboard"
    assert mb.dashboards[out["proposal"]["draft_id"]]["name"] == "My copy"


def test_gemini_bad_layout_requests_are_refused(svc, store, mb, alice, bob):
    script = [call("propose_layout", chart_id=60, action="remove"), Turn(text="That chart is not on this dashboard.")]
    out, model = run_agent(svc, store, alice, 4, script, "remove other chart")
    assert out["proposal"] is None and "not on one of the user" in model.results[0][0]["response"]["error"]
    script = [call("propose_layout", chart_id=41, action="explode"), Turn(text="I cannot do that.")]
    out, model = run_agent(svc, store, alice, 4, script, "explode")
    assert out["proposal"] is None and "Unknown layout action" in model.results[0][0]["response"]["error"]


def test_a_reopened_preview_knows_it_was_replaced(svc, mb, alice, bob):
    """BUG-29: a superseded preview was reopened with Approve on offer, then refused."""
    first = svc.propose_duplicate_dashboard(alice, 4, "One")
    svc.propose_duplicate_dashboard(alice, 4, "Two")
    assert svc.proposal(alice, first["id"])["status"] == "superseded"
    expect(404, svc.proposal, bob, first["id"])


def test_a_copy_is_summed_up_as_the_new_chart_not_a_change_to_its_source():
    from app.services.service import public

    p = {
        "id": "x",
        "kind": "duplicate_chart",
        "dashboard_id": 1,
        "chart_id": 41,
        "field": "duplicate",
        "status": "pending",
        "chart_name": "Monthly orders and revenue",
        "old": "",
        "new": 'A new chart "Late orders" (line) added at the bottom',
    }
    assert public(p)["summary"].startswith('A new chart "Late orders"') and "stays as it is" in public(p)["summary"]
