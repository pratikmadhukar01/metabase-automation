"""Layout changes (move / resize / remove, previewed on a draft dashboard), tabbed dashboards, chart-type warnings."""

import copy

import pytest

from app.changes import charts, layout
from app.core import security
from app.integrations import metabase as m
from app.integrations import shapes
from tests import fakes
from tests.helpers import expect

dc = fakes.dashcard
NAMES = {40: "Revenue", 41: "Trend", 42: "By Mode", 43: "By City", 60: "Chart 60", 70: "Orders", 71: "Profit"}
NAMES.update({80: "A1", 81: "A2", 82: "B1"})
COLUMNS = [{"name": "city", "base_type": "type/Text"}, {"name": "rev", "base_type": "type/Float"}]


@pytest.fixture
def mb(monkeypatch):
    cards = {cid: fakes.card(cid, name) for cid, name in NAMES.items()}
    cards[1] = fakes.card(1, "Two columns", result_metadata=COLUMNS)  # for the chart-type warnings
    cards[2] = fakes.card(2, "No columns known")
    dashboards = {
        4: {
            "id": 4,
            "name": "Sales",
            "parameters": [],
            "tabs": [],
            "dashcards": [
                dc(1, 40, 0, 0, 6, 4),
                dc(2, 41, 0, 6, 18, 4),
                dc(3, 42, 4, 0, 12, 6),
                dc(4, 43, 4, 12, 12, 6),
            ],
        },
        6: {"id": 6, "name": "Other", "parameters": [], "tabs": [], "dashcards": [dc(9, 60, 0, 0, 12, 4)]},
        7: {
            "id": 7,
            "name": "Single Tab",
            "parameters": [],
            "tabs": [{"id": 10, "dashboard_id": 7, "name": "Overview", "position": 0}],
            "dashcards": [
                dc(11, 70, 0, 0, 12, 4, tab_id=10, viz={"graph.show_values": True}),
                dc(12, 71, 0, 12, 12, 4, tab_id=10),
            ],
        },
        8: {
            "id": 8,
            "name": "Multi Tab",
            "parameters": [],
            "tabs": [
                {"id": 20, "dashboard_id": 8, "name": "Tab A", "position": 0},
                {"id": 21, "dashboard_id": 8, "name": "Tab B", "position": 1},
            ],
            "dashcards": [
                dc(21, 80, 0, 0, 12, 4, tab_id=20),
                dc(22, 81, 4, 0, 12, 4, tab_id=20),
                dc(23, 82, 0, 0, 12, 4, tab_id=21),
            ],
        },
    }
    return fakes.use(monkeypatch, fakes.FakeMetabase(cards, dashboards, rows=12))


@pytest.fixture
def alice(store):
    """Alice owns the Sales dashboard and the two tabbed dashboards."""
    uid = store.create_user("alice", security.hash_password("alice-pw"))
    for did, name in ((4, "Sales"), (7, "Single Tab"), (8, "Multi Tab")):
        store.add_dashboard(uid, did, name)
    return uid


def no_overlap(cards):
    return all(not layout.overlaps(a, b) for i, a in enumerate(cards) for b in cards[i + 1 :])


def test_grid_math_keeps_every_action_on_the_grid_without_overlaps(mb):
    cards = shapes.clean_dashcards(mb.dashboards[4]["dashcards"])
    out = layout.apply_layout(cards, 1, "full_width")
    me = next(c for c in out if c["id"] == 1)
    assert (me["col"], me["size_x"]) == (0, 24) and no_overlap(out)
    out = layout.apply_layout(cards, 3, "move_to_top")
    assert next(c for c in out if c["id"] == 3)["row"] == 0 and no_overlap(out)
    assert [c["id"] for c in layout.apply_layout(cards, 2, "remove")] == [1, 3, 4]
    up = layout.apply_layout(cards, 3, "move_up")  # swaps with what was above
    assert next(c for c in up if c["id"] == 3)["row"] == 0 and next(c for c in up if c["id"] == 1)["row"] > 0
    for act in layout.LAYOUT_ACTIONS:
        out = layout.apply_layout(cards, 3, act)
        assert no_overlap(out), act
        assert all(0 <= c["col"] and c["col"] + c["size_x"] <= 24 for c in out), act


def test_preview_is_a_rearranged_draft_and_only_the_owner_can_view_it(svc, mb, alice, bob):
    live_before = copy.deepcopy(mb.dashboards[4]["dashcards"])
    p = svc.propose_layout(alice, 4, 41, "full_width", "make trend full width")
    assert p["kind"] == "layout" and p["draft_id"] in mb.dashboards and p["draft_id"] != 4
    assert mb.dashboards[4]["dashcards"] == live_before
    assert mb.place(p["draft_id"], 41) == (0, 0, 24, 4) and no_overlap(mb.dashboards[p["draft_id"]]["dashcards"])
    assert "24 of 24 columns" in p["new"] and "18 of 24" in p["old"]
    assert svc.embed_token(alice, "dashboard", p["draft_id"])
    expect(403, svc.embed_token, bob, "dashboard", p["draft_id"])


def test_approve_applies_with_backup_and_undo_restores_every_position(svc, store, mb, alice):
    live_before = copy.deepcopy(mb.dashboards[4]["dashcards"])
    p = svc.propose_layout(alice, 4, 41, "full_width", "make trend full width")
    svc.approve(alice, p["id"])
    assert mb.place(4, 41) == (0, 0, 24, 4) and no_overlap(mb.dashboards[4]["dashcards"])
    assert p["draft_id"] not in mb.dashboards
    assert [b["name"] for b in store.backups_for(p["id"])] == ["layout_4"]
    svc.undo(alice, p["id"])
    assert sorted(layout.signature(mb.dashboards[4]["dashcards"])) == sorted(layout.signature(live_before))


def test_remove_takes_the_chart_off_this_dashboard_only_and_undo_puts_it_back(svc, mb, alice):
    r = svc.propose_layout(alice, 4, 43, "remove", "delete the city chart")
    assert r["new"] == "Removed from this dashboard" and 43 not in mb.card_ids(r["draft_id"])
    svc.approve(alice, r["id"])
    assert mb.card_ids(4) == [40, 41, 42] and 43 in mb.cards  # the chart itself still exists
    svc.undo(alice, r["id"])
    assert sorted(mb.card_ids(4)) == [40, 41, 42, 43] and mb.place(4, 43) == (4, 12, 12, 6)


def test_changed_layout_blocks_approve_and_a_later_edit_blocks_undo(svc, store, mb, alice):
    s = svc.propose_layout(alice, 4, 40, "wider", "x")
    mb.dashboards[4]["dashcards"][1]["size_y"] = 9  # someone else edited the layout
    expect(409, svc.approve, alice, s["id"])
    assert store.get_proposal(s["id"])["status"] == "stale"
    mb.dashboards[4]["dashcards"][1]["size_y"] = 4
    s2 = svc.propose_layout(alice, 4, 40, "wider", "x")
    svc.approve(alice, s2["id"])
    mb.dashboards[4]["dashcards"][1]["row"] += 1
    expect(409, svc.undo, alice, s2["id"])


def test_other_users_charts_unknown_actions_and_no_ops_refused(svc, mb, alice, bob):
    expect(400, svc.propose_layout, alice, 4, 60, "wider", "x")  # bob's chart
    expect(400, svc.propose_layout, alice, 4, 41, "explode", "x")
    expect(403, svc.propose_layout, alice, 6, 60, "wider", "x")
    expect(400, svc.propose_layout, alice, 4, 40, "move_to_top", "x")  # already at the top-left


def test_failed_preview_leaves_no_draft_and_old_drafts_are_cleaned_up(svc, mb, alice, monkeypatch):
    before = set(mb.dashboards)
    real = m.update_dashboard

    def boom(did, fields):
        if did not in (4, 6, 7, 8):
            raise m.MetabaseError("boom")
        return real(did, fields)

    monkeypatch.setattr(m, "update_dashboard", boom)
    expect(502, svc.propose_layout, alice, 4, 42, "taller", "x")
    assert set(mb.dashboards) == before
    monkeypatch.setattr(m, "update_dashboard", real)
    old = svc.propose_layout(alice, 4, 42, "taller", "x")
    assert svc.cleanup(-1) == 1 and old["draft_id"] not in mb.dashboards


def test_single_tab_dashboard_keeps_its_tab_ids_and_chart_settings(svc, mb, alice):
    t = svc.propose_layout(alice, 7, 70, "full_width", "single tab full width")
    assert t["draft_id"] in mb.dashboards and len(mb.dashboards[t["draft_id"]]["tabs"]) == 1
    assert mb.dashboards[t["draft_id"]]["tabs"][0]["id"] != 10  # the draft has its own tab ids
    svc.approve(alice, t["id"])
    assert mb.place(7, 70) == (0, 0, 24, 4) and t["draft_id"] not in mb.dashboards
    c70 = next(x for x in mb.dashboards[7]["dashcards"] if x["card_id"] == 70)
    assert c70["id"] == 11 and c70["dashboard_tab_id"] == 10
    assert c70["visualization_settings"] == {"graph.show_values": True}
    assert len(mb.dashboards[7]["tabs"]) == 1 and mb.dashboards[7]["tabs"][0]["id"] == 10


def test_multi_tab_move_does_not_disturb_the_other_tab(svc, mb, alice):
    t = svc.propose_layout(alice, 8, 81, "move_to_top", "move A2 to top of Tab A")
    assert t["draft_id"] in mb.dashboards
    svc.approve(alice, t["id"])
    assert mb.place(8, 81) == (0, 0, 12, 4)
    assert mb.place(8, 82) == (0, 0, 12, 4)  # the chart on Tab B is untouched
    assert next(x for x in mb.dashboards[8]["dashcards"] if x["card_id"] == 82)["dashboard_tab_id"] == 21


def test_invalid_tab_references_are_refused_before_any_metabase_write(svc, mb, alice):
    d7 = mb.dashboards[7]
    with pytest.raises(layout.LayoutValidationError, match="999"):
        payload = {"dashcards": [dict(shapes.clean_dashcards(d7["dashcards"])[0], dashboard_tab_id=999)]}
        layout.validate_dashboard_payload(d7, dict(payload, tabs=shapes.clean_tabs(d7["tabs"])))
    with pytest.raises(layout.LayoutValidationError, match="no tabs"):
        d4 = mb.dashboards[4]
        payload = {"dashcards": [dict(shapes.clean_dashcards(d4["dashcards"])[0], dashboard_tab_id=10)], "tabs": []}
        layout.validate_dashboard_payload(d4, payload)
    bad = svc.propose_layout(alice, 7, 71, "wider", "x")
    d7["dashcards"][1]["dashboard_tab_id"] = 999  # a broken tab reference in Metabase
    mb.writes.clear()
    expect(400, svc.approve, alice, bad["id"])
    assert mb.writes == [], f"an invalid tab reference must be refused before any write, got {mb.writes}"
    d7["dashcards"][1]["dashboard_tab_id"] = 10
    svc.reject(alice, bad["id"])


def test_chart_type_warnings(mb):
    two_columns = {"id": 1, "result_metadata": COLUMNS}
    assert charts.display_warnings(two_columns, "bar") == [] and charts.display_warnings(two_columns, "table") == []
    assert "slices" in charts.display_warnings(two_columns, "pie")[0]  # 12 rows from the fake
    assert "mislead" in charts.display_warnings(two_columns, "line")[0]
    assert "single value" in charts.display_warnings(two_columns, "scalar")[0]
    assert "two numeric" in charts.display_warnings(two_columns, "scatter")[0]
    assert charts.display_warnings({"id": 2}, "pie") == []
