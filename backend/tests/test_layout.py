"""Layout changes (move / resize / remove, previewed on a draft dashboard), tabbed dashboards, chart-type warnings."""

import copy

import pytest

from app.ai.agent import Turn
from app.changes import charts, layout
from app.integrations import metabase as m
from app.integrations import shapes
from tests import fakes
from tests.helpers import call, expect, run_agent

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
def alice(store, access):
    """Alice may change the Sales dashboard and the two tabbed dashboards."""
    uid = store.sign_in_user(101, "alice@example.test")["id"]
    for did, name in ((4, "Sales"), (7, "Single Tab"), (8, "Multi Tab")):
        access.grant(uid, did, name)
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
        out = layout.apply_layout(cards, 3, act, anchor=2 if act == "place_beside" else None,
                                  row_number=1 if act == "move_to_row" else None)  # fmt: skip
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


def places(mb, did):
    """{chart id: (row, col, width, height)} of every chart on a dashboard."""
    return {x["card_id"]: (x["row"], x["col"], x["size_x"], x["size_y"]) for x in mb.dashboards[did]["dashcards"]}


def test_arrange_gives_every_chart_the_same_size_n_per_row_on_every_tab(mb):
    cards = shapes.clean_dashcards(mb.dashboards[8]["dashcards"])
    out = layout.arrange(cards, [20, 21], 2, 6)
    by = {c["card_id"]: (c["row"], c["col"], c["size_x"], c["size_y"]) for c in out}
    assert by == {80: (0, 0, 12, 6), 81: (0, 12, 12, 6), 82: (0, 0, 12, 6)}  # A1, A2 side by side; B1 on Tab B
    stacked = layout.arrange(shapes.clean_dashcards(mb.dashboards[4]["dashcards"]), [None], 1, 5)
    assert [(c["row"], c["col"], c["size_x"], c["size_y"]) for c in stacked] == [
        (0, 0, 24, 5), (5, 0, 24, 5), (10, 0, 24, 5), (15, 0, 24, 5)
    ]  # fmt: skip
    for per_row in (1, 2, 3, 4):
        out = layout.arrange(cards, [20, 21], per_row, 4)
        for tab in (20, 21):
            assert no_overlap([c for c in out if c["dashboard_tab_id"] == tab])


def test_arrange_keeps_reading_order_and_headings_full_width_and_leaves_other_tabs(mb):
    heading = {**dc(30, None, 4, 0, 24, 1, tab_id=20), "visualization_settings": {"text": "## Part two"}}
    cards = shapes.clean_dashcards(mb.dashboards[8]["dashcards"] + [heading])
    cards[1]["row"] = 5  # A2 below the heading
    out = {c["id"]: c for c in layout.arrange(cards, [20], 3, 6)}
    assert (out[21]["row"], out[21]["size_x"]) == (0, 8)  # A1 alone in its row: the heading comes next
    assert (out[30]["row"], out[30]["col"], out[30]["size_x"], out[30]["size_y"]) == (6, 0, 24, 1)
    assert (out[22]["row"], out[22]["col"]) == (7, 0)
    assert (out[23]["row"], out[23]["size_x"], out[23]["size_y"]) == (0, 12, 4)  # Tab B untouched


def test_arrange_through_the_agent_previews_approves_and_undoes_the_whole_dashboard(svc, store, mb, alice):
    before = copy.deepcopy(mb.dashboards[8]["dashcards"])
    res, _ = run_agent(
        svc, store, alice, 8, [call("propose_arrange", per_row=2, height=6), Turn(text="Here it is.")],
        "two charts in one row, same size, for both tabs",
    )  # fmt: skip
    p = res["proposal"]
    assert p["kind"] == "layout" and p["chart_name"] == "All charts"
    assert p["old"] == "3 charts, each 12 of 24 columns wide and 4 rows tall"
    assert p["new"] == "3 charts, 2 per row, each 12 of 24 columns wide and 6 rows tall"
    assert places(mb, p["draft_id"])[81] == (0, 12, 12, 6) and mb.dashboards[8]["dashcards"] == before
    svc.approve(alice, p["id"])
    assert places(mb, 8) == {80: (0, 0, 12, 6), 81: (0, 12, 12, 6), 82: (0, 0, 12, 6)}
    svc.undo(alice, p["id"])
    assert sorted(layout.signature(mb.dashboards[8]["dashcards"])) == sorted(layout.signature(before))


def test_arrange_one_tab_by_name_defaults_to_the_usual_size_and_refuses_bad_input(svc, store, mb, alice):
    for args, error in (
        ({"tabs": ["Nope"]}, "There is no tab called Nope. Tabs: Tab A, Tab B."),
        ({"per_row": 6}, "per_row must be 1 to 4"),
        ({"height": 1}, "height must be 2 to 20"),
        ({"per_row": "two"}, "whole numbers"),
    ):
        res, model = run_agent(svc, store, alice, 8, [call("propose_arrange", **args), Turn(text="ok")], "x")
        assert error in model.results[0][0]["response"]["error"] and not res.get("proposal"), args
    res, _ = run_agent(
        svc, store, alice, 8, [call("propose_arrange", tabs=["tab b"], per_row=1), Turn(text="ok")],
        "make the charts on tab b full width",
    )  # fmt: skip
    p = res["proposal"]
    assert (
        p["chart_name"] == "Charts on Tab B"
        and p["new"] == "1 chart, 1 per row, each 24 of 24 columns wide and 4 rows tall"
    )
    svc.approve(alice, p["id"])
    assert places(mb, 8)[82] == (0, 0, 24, 4) and places(mb, 8)[80] == (0, 0, 12, 4)  # Tab A untouched


def test_arrange_that_changes_nothing_is_refused_and_a_renamed_tab_makes_it_stale(svc, store, mb, alice):
    res, model = run_agent(svc, store, alice, 7, [call("propose_arrange", per_row=2, height=4), Turn(text="ok")], "x")
    assert "already laid out like that" in model.results[0][0]["response"]["error"]
    res, _ = run_agent(
        svc, store, alice, 8, [call("propose_arrange", tabs=["Tab B"], per_row=1), Turn(text="ok")], "tab b full width"
    )
    mb.dashboards[8]["tabs"][1]["name"] = "Renamed"
    expect(409, svc.approve, alice, res["proposal"]["id"])


def test_one_chart_steps_are_refused_when_the_user_asks_to_lay_out_every_chart(svc, store, mb, alice):
    for said in ("all charts size should be same", "two charts in one row, distribute it for both tabs",
                 "make all charts width full and stacked one after another"):  # fmt: skip
        res, model = run_agent(svc, store, alice, 8, [call("propose_layout", chart_id=80, action="wider"),
                                                      Turn(text="ok")], said)  # fmt: skip
        assert "propose_arrange" in model.results[0][0]["response"]["error"], said
        assert not res.get("proposal")
    res, _ = run_agent(svc, store, alice, 4, [call("propose_layout", chart_id=41, action="wider"), Turn(text="ok")],
                       "make the trend chart wider")  # fmt: skip
    assert res["proposal"]["layout_action"] == "wider"  # one named chart: the step is fine
    res, _ = run_agent(svc, store, alice, 8, [call("propose_layout", chart_id=81, action="remove"), Turn(text="ok")],
                       "remove the A2 chart, all of it")  # fmt: skip
    assert res["proposal"]["layout_action"] == "remove"


def _odd_one_out(mb):
    """Tab A: A1 and A2 full width, then a half-width chart; Tab B: B1 half width."""
    d = mb.dashboards[8]
    d["dashcards"][0].update(row=0, size_x=24, size_y=6)
    d["dashcards"][1].update(row=6, size_x=24, size_y=6)
    d["dashcards"].append(dc(24, 70, 12, 0, 12, 6, tab_id=20))
    mb.cards[70] = fakes.card(70, "Orders")


def test_the_odd_chart_joins_the_others_when_no_size_is_asked(svc, store, mb, alice):
    """Reported: "why is the last chart not the same size as the others?" made every chart half width, like the last
    one. The last one must become like the others; each tab keeps the size most of its charts have."""
    _odd_one_out(mb)
    said = "why last chart is not same size as other charts?"
    res, model = run_agent(svc, store, alice, 8, [call("propose_arrange", per_row=2, height=6),
                                                  call("propose_arrange"), Turn(text="ok")], said)  # fmt: skip
    assert "did not ask for a size" in model.results[0][0]["response"]["error"]
    p = res["proposal"]
    assert p["new"] == ("4 charts; Tab A: 1 per row, each 24 of 24 columns wide and 6 rows tall; "
                        "Tab B: 2 per row, each 12 of 24 columns wide and 4 rows tall")  # fmt: skip
    svc.approve(alice, p["id"])
    assert places(mb, 8) == {80: (0, 0, 24, 6), 81: (6, 0, 24, 6), 70: (12, 0, 24, 6), 82: (0, 0, 12, 4)}


def test_a_size_the_user_asks_for_is_kept(svc, store, mb, alice):
    _odd_one_out(mb)
    for said, per_row in (("two charts per row", 2), ("put them side by side, 3 in a row", 3)):
        res, model = run_agent(svc, store, alice, 8, [call("propose_arrange", per_row=per_row), Turn(text="ok")], said)
        assert res["proposal"]["arrange"]["per_row"] == per_row, said
        svc.reject(alice, res["proposal"]["id"])
    store.add_message(alice, 8, "user", "two charts in one row")
    store.add_message(alice, 8, "assistant", "Done.")
    res, _ = run_agent(svc, store, alice, 8, [call("propose_arrange", per_row=2), Turn(text="ok")],
                       "still not in the same row")  # fmt: skip
    assert res["proposal"]["arrange"]["per_row"] == 2  # the size was given just before


def test_exact_sizes_half_width_and_twice_as_tall():
    """BUG-40: "both half width" made each a third (8 of 24); "twice as tall" made 6 rows 8."""
    from app.changes.layout import apply_layout

    cards = [{"id": 1, "card_id": 11, "row": 0, "col": 0, "size_x": 8, "size_y": 6},
             {"id": 2, "card_id": 12, "row": 0, "col": 8, "size_x": 8, "size_y": 6}]  # fmt: skip
    out = apply_layout(cards, 1, "set_size", {"size_x": 12})
    out = apply_layout(out, 2, "set_size", {"size_x": 12})
    assert [(c["col"], c["size_x"]) for c in out] in ([(0, 12), (8, 12)], [(0, 12), (12, 12)]) or all(
        c["size_x"] == 12 for c in out
    )
    out = apply_layout(cards, 1, "set_size", {"size_y": 12})
    assert out[0]["size_y"] == 12


def test_several_charts_to_the_top_side_by_side_in_order():
    """BUG-17: both number charts were set to column 1, row 1 (one under the other); now one row, in order."""
    from app.changes.layout import apply_layout, overlaps

    cards = [{"id": 1, "card_id": 11, "row": 0, "col": 0, "size_x": 12, "size_y": 6},
             {"id": 2, "card_id": 12, "row": 0, "col": 12, "size_x": 12, "size_y": 6},
             {"id": 3, "card_id": 13, "row": 6, "col": 0, "size_x": 12, "size_y": 4},
             {"id": 4, "card_id": 14, "row": 6, "col": 12, "size_x": 12, "size_y": 4}]  # fmt: skip
    out = {c["id"]: c for c in apply_layout(cards, 4, "move_to_top", None, [3])}
    assert (out[4]["row"], out[4]["col"]) == (0, 0) and (out[3]["row"], out[3]["col"]) == (0, 12)
    assert out[1]["row"] >= 4 and out[2]["row"] >= 4
    assert not any(overlaps(a, b) for a in out.values() for b in out.values() if a is not b)


def test_charts_named_in_the_order_said():
    from app.ai.tools.layout import charts_named

    dash = {
        "dashcards": [
            {"card": {"id": i, "name": n}}
            for i, n in (
                (1, "Count by City"),
                (2, "Customers by Segment"),
                (3, "Customers by City"),
                (4, "Customers by Signup Date"),
            )
        ]
    }
    assert charts_named(dash, "move Customers by Segment and Count by City to the top") == [
        (2, "Customers by Segment"),
        (1, "Count by City"),
    ]
    assert [c for c, _ in charts_named(dash, "the signup chart and the segment chart to the top")] == [4, 2]


def test_two_charts_asked_at_the_top_must_move_together(svc, mb, alice):
    """BUG-17 live: "move X and Y to the top, side by side" moved only X."""
    from app.ai import tools

    ctx = svc.context(alice, [4])
    names = {
        (dc.get("card") or {}).get("name"): (dc.get("card") or {}).get("id") for dc in ctx.dashboard(4)["dashcards"]
    }
    a, b = [n for n in names if n][-2:]
    ctx.said = f"move {a} and {b} to the top, side by side"
    err = tools.run_tool(ctx, "propose_layout", {"chart_id": names[a], "action": "move_to_top"})
    assert "together_with" in err["error"]
    ok = tools.run_tool(ctx, "propose_layout", {"chart_id": names[a], "action": "move_to_top",
                                                "together_with": [names[b]]})  # fmt: skip
    assert "error" not in ok and "side by side" in ok["to"]


def test_moving_two_charts_to_the_top_previews_and_applies(svc, mb, alice):
    """BUG-17 live: the preview failed with "One of the charts to move is no longer on the dashboard"."""
    p = svc.propose_tool(alice, 4, "propose_layout", {"chart_id": 43, "action": "move_to_top", "together_with": [42]},
                         "move By City and By Mode to the top")  # fmt: skip
    svc.approve(alice, p["id"])
    d = mb.dashboards[4]["dashcards"]
    at = {dc["card_id"]: (dc["row"], dc["col"]) for dc in d}
    assert at[43] == (0, 0) and at[42][0] == 0 and at[42][1] > 0 and no_overlap(d)


def test_full_width_charts_moved_to_the_top_together_share_the_row():
    """BUG-17 live: two full-width charts "side by side" at the top would still sit one under the other."""
    from app.changes.layout import apply_layout

    cards = [{"id": i, "card_id": 10 + i, "row": 6 * i, "col": 0, "size_x": 24, "size_y": 6} for i in range(1, 4)]
    out = {c["id"]: c for c in apply_layout(cards, 3, "move_to_top", None, [2])}
    assert (out[3]["row"], out[3]["col"], out[3]["size_x"]) == (0, 0, 12)
    assert (out[2]["row"], out[2]["col"], out[2]["size_x"]) == (0, 12, 12)
    assert out[1]["row"] >= 6 and out[1]["size_x"] == 24


# ---------------------------------------------------------------- beside a chart / into row N (live, 18 Dec)
def place(out, i):
    c = next(c for c in out if c["id"] == i)
    return c["row"], c["col"], c["size_x"], c["size_y"]


def test_beside_a_chart_keeps_that_chart_where_it_is(mb):
    """Live: "add the pie beside Order Count by Status" moved both charts to the top."""
    cards = shapes.clean_dashcards(mb.dashboards[4]["dashcards"])
    out = layout.apply_layout(cards, 1, "place_beside", anchor=4)  # row 4 is full: the others move along (BUG-101)
    assert place(out, 4)[2:] == (12, 6) and place(out, 1)[0] == place(out, 4)[0]  # By City keeps its width
    assert {place(out, 1)[1], place(out, 4)[1]} == {0, 12} and no_overlap(out)
    room = [dict(c, size_x=6) if c["id"] == 4 else c for c in cards]  # free columns to its right
    out = layout.apply_layout(room, 1, "place_beside", anchor=4)
    assert place(out, 4) == (4, 12, 6, 6) and place(out, 1) == (4, 18, 6, 6) and no_overlap(out)


def test_into_the_second_row_of_charts(mb):
    """Live: "on second row" went to row 1."""
    cards = shapes.clean_dashcards(mb.dashboards[4]["dashcards"])
    out = layout.apply_layout(cards, 2, "move_to_row", row_number=2)  # Trend leaves row 1; row 2 is full
    assert place(out, 2) == (4, 0, 18, 4) and place(out, 3)[0] == place(out, 4)[0] == 8  # its own row 2
    assert [c["id"] for c in layout.chart_rows(out)[1]] == [2] and no_overlap(out)
    room = [dict(c, size_x=6) if c["id"] == 4 else c for c in cards]
    out = layout.apply_layout(room, 1, "move_to_row", row_number=2)  # a free place in row 2: it goes there
    assert place(out, 1) == (4, 18, 6, 4) and place(out, 4) == (4, 12, 6, 6) and no_overlap(out)


@pytest.mark.parametrize("said, want", [
    ("can you add recently added pie chart beside By City chart ?", ("place_beside", 43)),
    ("put Revenue next to By Mode", ("place_beside", 42)),
    ("move it to the second row", ("move_to_row", 2)),
    ("put Revenue on row 3", ("move_to_row", 3)),
    ("move Revenue to the top", None),
])  # fmt: skip
def test_the_users_words_decide_the_place(mb, said, want):
    from app.ai.tools.layout import placement_asked

    assert placement_asked(m.get_dashboard(4), said, 40) == want


def test_beside_is_kept_even_when_the_model_sends_it_to_the_top(svc, store, mb, alice):
    res, _ = run_agent(svc, store, alice, 4, [call("propose_layout", chart_id=40, action="move_to_top",
                                                   together_with=[43]), Turn(text="ok")],
                       "can you put Revenue beside By City chart ?")  # fmt: skip
    p = res["proposal"]
    assert p["layout_action"] == "place_beside" and 'Beside "By City", which keeps its size' in p["new"]
    svc.approve(alice, p["id"])
    assert mb.place(4, 43)[0] == mb.place(4, 40)[0] and mb.place(4, 43)[2] == 12
    assert no_overlap(mb.dashboards[4]["dashcards"])


# ---------------------------------------------------------------- a new chart fills an empty place (live, 523)
def box(r, c, x, y):
    return {"row": r, "col": c, "size_x": x, "size_y": y}


def test_a_new_chart_fills_the_first_empty_place_it_fits():
    """Live: "Total Customers" alone on the first row (12 free columns): new half-width charts went to the bottom."""
    cards = [box(0, 0, 12, 6), box(6, 0, 12, 6), box(6, 12, 12, 6), box(12, 0, 12, 6)]
    assert layout.free_spot(cards, 12, 6) == (0, 12)  # beside Total Customers, not row 18
    full = [box(0, 0, 12, 6), box(0, 12, 12, 6), box(6, 0, 12, 6)]
    assert layout.free_spot(full, 12, 6) == (6, 12)  # the last row's free half
    assert layout.free_spot(full + [box(6, 12, 12, 6)], 12, 6) == (12, 0)  # no room: a new row at the end
    short = [box(0, 0, 12, 6), box(0, 12, 12, 2), box(6, 0, 24, 6)]  # a 4-row hole under a short chart
    assert layout.free_spot(short, 12, 6) == (12, 0)  # too small for a 6-row chart: never on top of another
    assert layout.free_spot(short, 12, 4) == (2, 12)
    assert layout.free_spot([], 12, 6) == (0, 0)


def test_new_chart_on_the_dashboard_goes_into_the_gap(mb):
    cards = shapes.clean_dashcards(mb.dashboards[4]["dashcards"])  # row 0: 6 + 18 wide; row 4: 12 + 12
    out = layout.add_dashcard([c for c in cards if c["id"] != 2], 99, like={"size_x": 12, "size_y": 4})
    new = next(c for c in out if c["id"] == -1)
    assert (new["row"], new["col"]) == (0, 6) and no_overlap(out)


def test_number_tiles_named_as_a_group_are_moved_not_the_whole_layout(svc, store, mb, alice):
    # live Q15: "Put all the number tiles in one row at the top" laid out all 24 charts 3 per row
    mb.cards[40]["display"] = mb.cards[43]["display"] = "scalar"
    said = "Put all the number tiles in one row at the top"
    res, model = run_agent(svc, store, alice, 4, [call("propose_layout", chart_id=43, action="move_to_top",
                                                       together_with=[40], width="half"), Turn(text="ok")], said)  # fmt: skip
    assert res["proposal"]["layout_action"] == "move_to_top"
    res, model = run_agent(svc, store, alice, 4, [call("propose_layout", chart_id=41, action="move_to_top"),
                                                  Turn(text="ok")], said)  # fmt: skip
    assert "propose_arrange" in model.results[0][0]["response"]["error"]  # a bar chart is not a number tile
    # live (fix re-test): moved one tile at a time, each push moved the others out of the row
    for script in ([call("propose_layout", chart_id=43, action="move_to_top")],
                   [call("propose_layout", chart_id=40, action="place_beside", beside=43)]):  # fmt: skip
        res, model = run_agent(
            svc, store, alice, 4, [*script, Turn(text="ok")], "Move the number tiles to the top, all in one row"
        )
        err = model.results[0][0]["response"]["error"]
        assert "ONE call" in err and "together_with" in err and not res.get("proposal")


def test_kind_named_only_for_a_group_of_that_type():
    from app.ai.tools.context import kind_named

    assert kind_named("put the KPIs in one row", "scalar") and kind_named("all bar charts 2 per row", "bar")
    assert not kind_named("put all charts in one row", "scalar") and not kind_named("two charts in one row", "row")


# ---------------------------------------------------------------- BUG-119: a gap at the start of a row
def _gap_row():
    """Row 2 of the tab: a gap at columns 0-7, then two charts (live, dashboard 282 tab 2)."""
    return [dc(31, 90, 0, 0, 8, 6), dc(32, 91, 0, 8, 8, 6), dc(33, 92, 0, 16, 8, 6),
            dc(34, 93, 6, 8, 8, 6), dc(35, 94, 6, 16, 8, 6)]  # fmt: skip


def test_close_gap_slides_the_whole_row_left_in_order():
    out = layout.apply_layout(shapes.clean_dashcards(_gap_row()), 34, "close_gap")
    at = {c["id"]: (c["row"], c["col"], c["size_x"]) for c in out}
    assert at[34] == (6, 0, 8) and at[35] == (6, 8, 8) and at[31] == (0, 0, 8) and no_overlap(out)


def test_close_gap_on_row_n_of_the_tab_whichever_chart_is_named():
    out = layout.apply_layout(shapes.clean_dashcards(_gap_row()), 31, "close_gap", row_number=2)
    at = {c["id"]: c["col"] for c in out}
    assert (at[34], at[35], at[31], at[32]) == (0, 8, 0, 8)


def test_move_left_into_a_gap_takes_the_charts_beside_it_along():
    """Live: "move all two charts to left" moved one chart over the gap, leaving a gap after it."""
    out = layout.apply_layout(shapes.clean_dashcards(_gap_row()), 34, "move_left")
    at = {c["id"]: c["col"] for c in out}
    assert (at[34], at[35]) == (0, 8) and no_overlap(out)


@pytest.mark.parametrize(
    "said, asked",
    [
        ("can we rearrange second row of second tab? there is gap at first plcae", ("close_gap", 2)),
        ("move all two charts to left.", ("close_gap", None)),
        ("move both charts of the second row to the left", ("close_gap", 2)),
        ("there is an empty space at the start of row 3", ("close_gap", 3)),
        ("can we rearrange second row of second tab?", None),  # which row, not where to
        ("put it on the second row", ("move_to_row", 2)),
        ("move Sales Total to row 3", ("move_to_row", 3)),
    ],
)
def test_the_users_words_about_rows_and_gaps(mb, said, asked):
    from app.ai.tools.layout import placement_asked

    assert placement_asked(mb.dashboards[4], said, 40) == asked


def test_a_gap_ask_previews_every_chart_that_moves(svc, store, mb, alice):
    mb.dashboards[4]["dashcards"] = _gap_row()
    for cid in (90, 91, 92, 93, 94):
        mb.cards.setdefault(cid, fakes.card(cid, f"Chart {cid}"))
    model_move = call("propose_layout", chart_id=93, action="move_to_top")
    out, _ = run_agent(svc, store, alice, 4, [model_move], "can we rearrange second row? there is gap at first place")
    p = out["proposal"]
    assert p["layout_action"] == "close_gap" and "Chart 93, Chart 94 move left" in p["new"]


def test_a_row_with_no_gap_or_a_chart_already_there_gives_no_preview(svc, store, mb, alice):
    """Live (523): "there is gap at first place" with no gap, and "put Total Revenue on the second row" where it
    already was, were both previewed with nothing moving."""
    gap = [call("propose_layout", chart_id=40, action="close_gap"), Turn(text="That row has no gap.")]
    out, model = run_agent(svc, store, alice, 4, gap, "there is a gap in the first row")
    assert out["proposal"] is None and "no gap" in str(model.results[0])
    there = [call("propose_layout", chart_id=42, action="move_to_row", row=2), Turn(text="It is already there.")]
    out, model = run_agent(svc, store, alice, 4, there, f"put {NAMES[42]} on the second row")
    assert out["proposal"] is None and "would not change anything" in str(model.results[0])


def test_a_gap_ask_sent_with_a_width_is_still_a_gap_fix(svc, store, mb, alice):
    """BUG-122 (live): "second row has a gap on the left, pls fix" was sent as move_to_top with width full, and the
    width made Total Customers full width."""
    mb.dashboards[4]["dashcards"] = _gap_row()
    for cid in (90, 91, 92, 93, 94):
        mb.cards.setdefault(cid, fakes.card(cid, f"Chart {cid}"))
    for action in ("move_to_top", "full_width"):
        sent = call("propose_layout", chart_id=90, action=action, width="full")
        out, _ = run_agent(svc, store, alice, 4, [sent], "second row has a gap on the left, pls fix")
        p = out["proposal"]
        assert p["layout_action"] == "close_gap" and "Chart 93, Chart 94 move left" in p["new"], action
