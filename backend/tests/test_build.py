"""Building: new filters, connecting a filter, new tabs, headings/text, new charts and new dashboards from scratch.
The formats were first checked on the real Metabase (v0.65); here it is the fake."""

import copy

import pytest

from app.ai import tools
from app.ai.agent import Turn
from app.integrations import mbql
from app.integrations.shapes import native_sql
from app.services.service import public
from tests import fakes
from tests.helpers import call, expect, run_agent

FIELDS = [
    {"id": 72, "name": "id", "base_type": "type/Integer"},
    {"id": 73, "name": "city", "base_type": "type/Text"},
    {"id": 74, "name": "payment_mode", "base_type": "type/Text"},
    {"id": 75, "name": "amount", "base_type": "type/Decimal"},
    {"id": 76, "name": "created_at", "base_type": "type/Date"},
]
SQL = "SELECT SUM(amount) AS revenue FROM orders WHERE 1=1 [[AND city = {{city}}]]"
CITY_TAG = {"city": {"name": "city", "id": "t1", "type": "text", "display-name": "City"}}
QB = mbql.build(mbql.check({"metric": "avg", "column": "amount", "group_by": ["city"]}, FIELDS), 9, 2, FIELDS)
COUNT = {"metric": "count", "group_by": ["payment_mode"]}


def sql_card(cid, name, tags=None):
    dq = {"type": "native", "database": 2, "native": {"query": SQL, "template-tags": copy.deepcopy(tags or {})}}
    return fakes.card(cid, name, "scalar", dataset_query=dq)


@pytest.fixture
def mb(monkeypatch):
    cards = {
        41: sql_card(41, "Revenue", CITY_TAG),
        42: sql_card(42, "Revenue (no variable)"),
        50: fakes.card(50, "Avg by city", "bar", dataset_query=copy.deepcopy(QB)),
    }
    dashboards = {
        4: {
            "id": 4,
            "name": "Sales",
            "collection_id": 5,
            "parameters": [{"id": "pcity", "name": "City", "slug": "city", "type": "string/=", "sectionId": "string"}],
            "dashcards": [fakes.dashcard(i, cid, row=(i - 1) * 4) for i, cid in ((1, 41), (2, 42), (3, 50))],
        },
        6: {"id": 6, "name": "Other", "parameters": [], "dashcards": []},
    }
    metadata = {"tables": [{"id": 9, "name": "orders", "fields": FIELDS}]}
    return fakes.use(monkeypatch, fakes.FakeMetabase(cards, dashboards, metadata=metadata))


def build(svc, user, tool, **args):
    return svc.propose_tool(user, 4, tool, args, "test")


def links(mb, did, param_id):
    """{chart id: target} for one filter on one dashboard."""
    return {
        dc["card_id"]: pm["target"]
        for dc in mb.dashboards[did]["dashcards"]
        for pm in dc.get("parameter_mappings") or []
        if pm["parameter_id"] == param_id
    }


# ---------------------------------------------------------------- filters
def test_new_filter_connects_the_charts_that_can_use_it(svc, store, mb, alice):
    p = build(svc, alice, "propose_add_filter", column="payment_mode", label="Payment mode")
    assert p["kind"] == "dashboard_edit" and p["draft_id"] in mb.dashboards
    assert [x["name"] for x in mb.dashboards[4]["parameters"]] == ["City"]  # live untouched
    assert "1 of 3 charts" in public(p)["new"] and any("cannot use this filter" in w for w in p["warnings"])
    svc.approve(alice, p["id"])
    prm = mb.dashboards[4]["parameters"][-1]
    assert (prm["name"], prm["type"], prm["slug"]) == ("Payment mode", "string/=", "payment_mode")
    assert links(mb, 4, prm["id"]) == {
        50: ["dimension", ["field", 74, {"base-type": "type/Text"}], {"stage-number": 0}]
    }
    assert p["draft_id"] not in mb.dashboards and store.backups_for(p["id"])
    svc.undo(alice, p["id"])
    assert [x["name"] for x in mb.dashboards[4]["parameters"]] == ["City"] and not links(mb, 4, prm["id"])


def test_date_range_filter_with_a_default(svc, mb, alice):
    p = build(svc, alice, "propose_add_filter", column="created_at", label="Order date", default="past 30 days")
    svc.approve(alice, p["id"])
    prm = mb.dashboards[4]["parameters"][-1]
    assert prm["type"] == "date/all-options" and prm["default"] == "past30days"
    assert list(links(mb, 4, prm["id"])) == [50]


def test_connect_existing_filter_reaches_sql_variables_and_query_builder_charts(svc, mb, alice):
    p = build(svc, alice, "propose_connect_filter", filter_name="City")
    assert public(p)["old"] == "Connected to 0 charts" and "2 charts" in public(p)["new"]
    svc.approve(alice, p["id"])
    got = links(mb, 4, "pcity")
    assert got[41] == ["variable", ["template-tag", "city"]]
    assert got[50][0] == "dimension" and got[50][1][1] == 73 and 42 not in got
    svc.undo(alice, p["id"])
    assert not links(mb, 4, "pcity")


FILTER_REFUSALS = {
    "unknown column": ({"column": "price"}, "Unknown column"),
    "exists already": ({"column": "city", "label": "City"}, "already a filter"),
    "bad date default": ({"column": "created_at", "default": "someday"}, "date filter"),
}


@pytest.mark.parametrize("name", FILTER_REFUSALS)
def test_filter_refusals_create_nothing(svc, mb, alice, name):
    args, words = FILTER_REFUSALS[name]
    assert words in expect(400, build, svc, alice, "propose_add_filter", **args)
    assert set(mb.dashboards) == {4, 6} and not mb.writes


# ---------------------------------------------------------------- tabs and text
def test_first_tab_puts_current_charts_on_overview_and_moves_chosen_ones(svc, mb, alice):
    p = build(svc, alice, "propose_add_tab", name="Trends", chart_ids=[50])
    assert public(p)["new"] == "Tabs: Overview (the other charts), Trends (with Avg by city moved there)"  # never "all"
    svc.approve(alice, p["id"])
    tabs = {t["name"]: t["id"] for t in mb.dashboards[4]["tabs"]}
    assert list(tabs) == ["Overview", "Trends"]
    where = {dc["card_id"]: dc["dashboard_tab_id"] for dc in mb.dashboards[4]["dashcards"]}
    assert where == {41: tabs["Overview"], 42: tabs["Overview"], 50: tabs["Trends"]}
    assert mb.place(4, 50)[0] == 0  # top of the new tab
    svc.undo(alice, p["id"])
    assert mb.dashboards[4]["tabs"] == [] and all(
        dc.get("dashboard_tab_id") is None for dc in mb.dashboards[4]["dashcards"]
    )


def test_tab_names_must_be_new(svc, mb, alice):
    mb.dashboards[4]["tabs"] = [{"id": 7, "name": "Trends", "position": 0}]
    for dc in mb.dashboards[4]["dashcards"]:
        dc["dashboard_tab_id"] = 7
    assert "already a tab" in expect(400, build, svc, alice, "propose_add_tab", name="trends")


def _two_tabs(mb):
    mb.dashboards[4]["tabs"] = [{"id": 7, "name": "Tab 1", "position": 0}, {"id": 8, "name": "Tab 2", "position": 1},
                                {"id": 9, "name": "Trends", "position": 2}]  # fmt: skip
    for dc in mb.dashboards[4]["dashcards"]:
        dc["dashboard_tab_id"] = 7


def test_rename_tabs_by_name_then_undo(svc, mb, alice):
    _two_tabs(mb)
    renames = [
        {"what": "tab", "name": "tab 1", "new_name": "First Tab"},
        {"what": "tab", "name": "Tab 2", "new_name": "Second Tab"},
    ]
    p = build(svc, alice, "propose_rename", renames=renames)
    assert public(p)["new"] == "Tabs: First Tab, Second Tab" and public(p)["old"] == "Tabs: Tab 1, Tab 2"
    assert [t["name"] for t in mb.dashboards[4]["tabs"]] == ["Tab 1", "Tab 2", "Trends"]  # nothing changed yet
    svc.approve(alice, p["id"])
    assert [t["name"] for t in mb.dashboards[4]["tabs"]] == ["First Tab", "Second Tab", "Trends"]
    assert {c["name"] for c in mb.cards.values()} >= {"Revenue"}  # no chart was renamed
    svc.undo(alice, p["id"])
    assert [t["name"] for t in mb.dashboards[4]["tabs"]] == ["Tab 1", "Tab 2", "Trends"]


def _tab_of(mb):
    """{chart id: tab name} on dashboard 4."""
    names = {t["id"]: t["name"] for t in mb.dashboards[4]["tabs"]}
    return {dc["card_id"]: names.get(dc.get("dashboard_tab_id")) for dc in mb.dashboards[4]["dashcards"]}


def _split_tabs(mb):
    """Tab 1: Revenue; Tab 2: Revenue (no variable), Avg by city and a heading."""
    _two_tabs(mb)
    d = mb.dashboards[4]
    d["tabs"] = d["tabs"][:2]
    for dc, tab, row in zip(d["dashcards"], (7, 8, 8), (0, 1, 5)):
        dc["dashboard_tab_id"], dc["row"] = tab, row
    d["dashcards"].append(
        {**fakes.dashcard(9, None, 0, 0, 24, 1, tab_id=8), "visualization_settings": {"text": "## Two"}}
    )


def test_remove_a_tab_moves_its_charts_below_the_others_and_undo_brings_the_tab_back(svc, mb, alice):
    _split_tabs(mb)
    before = copy.deepcopy(mb.dashboards[4])
    p = build(svc, alice, "propose_remove_tab", name="tab 2", move_to="Tab 1")
    assert public(p)["old"] == "Tabs: Tab 1 (1 chart), Tab 2 (2 charts)"
    assert public(p)["new"] == "Tabs: Tab 1 (3 charts) (Revenue (no variable), Avg by city moved to Tab 1)"
    assert "no chart is deleted" in p["warnings"][0]
    assert [t["name"] for t in mb.dashboards[p["draft_id"]]["tabs"]] == ["Tab 1"]
    assert mb.dashboards[4]["tabs"] == before["tabs"]  # live untouched until Approve
    svc.approve(alice, p["id"])
    d = mb.dashboards[4]
    assert [t["name"] for t in d["tabs"]] == ["Tab 1"] and set(_tab_of(mb).values()) == {"Tab 1"}
    rows = {dc["id"]: dc["row"] for dc in d["dashcards"]}
    assert (rows[9], rows[2], rows[3]) == (4, 5, 9)  # below Revenue (rows 0-3), heading first, order kept
    assert {41, 42, 50} <= set(mb.cards)  # no chart deleted
    svc.undo(alice, p["id"])
    assert [t["name"] for t in d["tabs"]] == ["Tab 1", "Tab 2"]
    assert _tab_of(mb) == {41: "Tab 1", 42: "Tab 2", 50: "Tab 2", None: "Tab 2"}
    assert sorted((dc["row"], dc["col"]) for dc in d["dashcards"]) == sorted(
        (dc["row"], dc["col"]) for dc in before["dashcards"]
    )


def test_move_charts_onto_an_existing_tab_by_id_or_a_whole_tab(svc, mb, alice):
    _split_tabs(mb)
    p = build(svc, alice, "propose_move_to_tab", tab="Tab 1", chart_ids=[50])
    assert public(p)["new"] == "Tabs: Tab 1 (2 charts), Tab 2 (1 chart) (Avg by city moved to Tab 1)"
    svc.approve(alice, p["id"])
    assert _tab_of(mb)[50] == "Tab 1" and _tab_of(mb)[42] == "Tab 2" and mb.place(4, 50)[0] == 4
    svc.undo(alice, p["id"])
    p = build(svc, alice, "propose_move_to_tab", tab="Tab 1", from_tab="Tab 2")
    svc.approve(alice, p["id"])
    assert set(_tab_of(mb).values()) == {"Tab 1"} and [t["name"] for t in mb.dashboards[4]["tabs"]] == [
        "Tab 1",
        "Tab 2",
    ]


@pytest.mark.parametrize("tool, args, words", [
    ("propose_remove_tab", {"name": "Nope"}, "There is no tab called 'Nope'. Tabs: Tab 1, Tab 2."),
    ("propose_remove_tab", {"name": "Tab 2", "move_to": "Tab 2"}, "another tab than the one being removed"),
    ("propose_move_to_tab", {"tab": "Tab 9", "chart_ids": [50]}, "For a new tab use propose_add_tab"),
    ("propose_move_to_tab", {"tab": "Tab 2", "chart_ids": [50]}, "Nothing to move"),
    ("propose_move_to_tab", {"tab": "Tab 1", "chart_ids": [999]}, "Chart 999 is not on this dashboard"),
    ("propose_move_to_tab", {"tab": "Tab 2", "from_tab": "Tab 2"}, "already on that tab"),
])  # fmt: skip
def test_tab_move_and_remove_refusals(svc, mb, alice, tool, args, words):
    _split_tabs(mb)
    assert words in expect(400, build, svc, alice, tool, **args)


def _tiles(mb):
    """[(chart id, tab name)] of every chart tile on dashboard 4: a chart shown on two tabs is there twice."""
    names = {t["id"]: t["name"] for t in mb.dashboards[4]["tabs"]}
    return sorted((dc["card_id"], names.get(dc.get("dashboard_tab_id"))) for dc in mb.dashboards[4]["dashcards"]
                  if dc.get("card_id"))  # fmt: skip


def test_a_new_tab_with_the_same_charts_keeps_them_on_the_first_tab_too(svc, mb, alice):
    """Reported: "add new tab with same charts as this" moved the charts off the first tab."""
    p = build(svc, alice, "propose_add_tab", name="Overview", chart_ids=[41, 42, 50], keep_original=True)
    assert public(p)["new"] == (
        "Tabs: Main (all current charts), Overview (also showing Revenue, Revenue (no variable), Avg by city; "
        "they stay where they are too)"
    )
    before = {dc["card_id"]: (dc["row"], dc["col"], dc["size_x"], dc["size_y"]) for dc in mb.dashboards[4]["dashcards"]}
    svc.approve(alice, p["id"])
    assert _tiles(mb) == [
        (41, "Main"),
        (41, "Overview"),
        (42, "Main"),
        (42, "Overview"),
        (50, "Main"),
        (50, "Overview"),
    ]
    d = mb.dashboards[4]
    tab = {t["name"]: t["id"] for t in d["tabs"]}
    for name in ("Main", "Overview"):  # both tabs laid out as the dashboard was: same places and sizes
        on = {dc["card_id"]: (dc["row"], dc["col"], dc["size_x"], dc["size_y"]) for dc in d["dashcards"]
              if dc.get("dashboard_tab_id") == tab[name]}  # fmt: skip
        assert on == before
    shown = [dc for dc in d["dashcards"] if dc["card_id"] == 41]  # the same chart, its filter connections too
    assert shown[0]["parameter_mappings"] == shown[1]["parameter_mappings"]
    svc.undo(alice, p["id"])
    assert d["tabs"] == [] and _tiles(mb) == [(41, None), (42, None), (50, None)]


def test_same_charts_onto_an_existing_tab_or_a_whole_tab_as_well(svc, mb, alice):
    _split_tabs(mb)
    p = build(svc, alice, "propose_move_to_tab", tab="Tab 1", chart_ids=[50], keep_original=True)
    assert (
        public(p)["new"]
        == "Tabs: Tab 1 (2 charts), Tab 2 (2 charts) (Avg by city also shown on Tab 1; they stay where they are too)"
    )
    svc.approve(alice, p["id"])
    assert _tiles(mb) == [(41, "Tab 1"), (42, "Tab 2"), (50, "Tab 1"), (50, "Tab 2")]
    svc.undo(alice, p["id"])
    p = build(svc, alice, "propose_move_to_tab", tab="Tab 1", from_tab="Tab 2", keep_original=True)
    assert public(p)["old"] == "Tabs: Tab 1 (1 chart), Tab 2 (2 charts)"
    assert public(p)["new"].startswith("Tabs: Tab 1 (3 charts), Tab 2 (2 charts)")
    svc.approve(alice, p["id"])
    assert _tiles(mb) == [(41, "Tab 1"), (42, "Tab 1"), (42, "Tab 2"), (50, "Tab 1"), (50, "Tab 2")]
    texts = [dc for dc in mb.dashboards[4]["dashcards"] if not dc.get("card_id")]
    assert len(texts) == 2  # the tab's heading is shown on Tab 1 too


@pytest.mark.parametrize("said, keep, words", [
    ("can you please add new tab Overview with same charts as this?", False, "SAME charts"),
    ("put these charts on a new tab as well, call it Overview", False, "SAME charts"),
    ("copy all charts to a new tab named overview", False, "SAME charts"),
    ("move these charts to a new tab Overview", True, "MOVE the charts"),
])  # fmt: skip
def test_the_tab_tool_must_do_what_the_user_said_move_or_keep(svc, store, mb, alice, said, keep, words):
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Overview", "chart_ids": [41, 42], "keep_original": keep}}]),
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Overview", "chart_ids": [41, 42], "keep_original": not keep}}]),
        Turn(text="Here it is."),
    ], said)  # fmt: skip
    assert words in model.results[0][0]["response"]["error"]
    assert res["proposal"]["edit"].get("keep", False) is (not keep)


def test_a_yes_to_the_offer_of_the_same_charts_keeps_them(svc, store, mb, alice):
    store.add_message(alice, 4, "user", "I want an Overview tab")
    store.add_message(alice, 4, "assistant", "Should the Overview tab show the same charts as the dashboard has now?")
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Overview", "chart_ids": [41]}}]),
        Turn(text="ok"),
    ], "yes please")  # fmt: skip
    assert "SAME charts" in model.results[0][0]["response"]["error"]


def test_a_plain_new_tab_or_unclear_wording_is_left_to_the_model(svc, store, mb, alice):
    for said, args in [
        ("add a tab called Trends with Avg by city", {"chart_ids": [50]}),
        ("add an empty tab called Trends", {"keep_original": True}),
    ]:  # no charts: nothing to check
        res, _ = run_agent(svc, store, alice, 4, [
            Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Trends", **args}}]), Turn(text="ok"),
        ], said)  # fmt: skip
        assert res["proposal"] is not None
        svc.reject(alice, res["proposal"]["id"])


def test_the_only_tab_cannot_be_removed_and_a_dashboard_without_tabs_has_none(svc, mb, alice):
    assert "no tabs" in expect(400, build, svc, alice, "propose_remove_tab", name="Overview")
    mb.dashboards[4]["tabs"] = [{"id": 7, "name": "Only", "position": 0}]
    for dc in mb.dashboards[4]["dashcards"]:
        dc["dashboard_tab_id"] = 7
    assert "only tab" in expect(400, build, svc, alice, "propose_remove_tab", name="Only")


def test_the_reported_chat_moves_and_removes_the_tab_instead_of_renaming_charts(svc, store, mb, alice):
    """Reported: "move all charts from second tab to first and delete second tab" renamed two charts "Overview"."""
    _split_tabs(mb)
    mb.dashboards[4]["tabs"][0]["name"] = "Overview"
    said = "can you help me move all charts from second tab to first and delete second tab after it ?"
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Overview", "chart_ids": [42, 50]}},
                    {"name": "propose_change", "args": {"field": "name", "chart_id": 42, "new_value": "Overview"}},
                    {"name": "propose_change", "args": {"field": "name", "chart_id": 50, "new_value": "Overview"}}]),
        Turn(calls=[{"name": "propose_remove_tab", "args": {"name": "Tab 2", "move_to": "Overview"}}]),
        Turn(text="Here it is."),
    ], said)  # fmt: skip
    errors = [r["response"].get("error", "") for r in model.results[0]]
    assert "propose_move_to_tab" in errors[0] and all("Do not rename charts" in e for e in errors[1:])
    p = res["proposal"]
    assert p["edit"] == {"type": "remove_tab", "name": "Tab 2", "move_to": "Overview"}
    svc.approve(alice, p["id"])
    assert set(_tab_of(mb).values()) == {"Overview"} and mb.cards[42]["name"] == "Revenue (no variable)"


def test_a_chart_may_still_get_a_title_that_matches_a_tab_when_the_user_asks_for_that_title(svc, store, mb, alice):
    _split_tabs(mb)
    res, model = run_agent(svc, store, alice, 4, [call("propose_change", chart_id=50, field="name", new_value="Tab 2"),
                                                  Turn(text="ok")], "rename Avg by city to Tab 2")  # fmt: skip
    assert res["proposal"]["new"] == "Tab 2"
    res, model = run_agent(svc, store, alice, 4, [call("propose_change", chart_id=50, field="name", new_value="Tab 1"),
                                                  Turn(text="ok")], "put avg by city on the first one")  # fmt: skip
    assert "Do not rename charts" in model.results[0][0]["response"]["error"]


def test_rename_a_filter_keeps_its_links(svc, mb, alice):
    before = links(mb, 4, "pcity")
    p = build(svc, alice, "propose_rename", renames=[{"what": "filter", "name": "city", "new_name": "Town"}])
    svc.approve(alice, p["id"])
    assert [x["name"] for x in mb.dashboards[4]["parameters"]] == ["Town"] and links(mb, 4, "pcity") == before
    svc.undo(alice, p["id"])
    assert [x["name"] for x in mb.dashboards[4]["parameters"]] == ["City"]


def test_remove_filters_keeps_charts_and_undo_brings_them_back(svc, mb, alice):
    before = links(mb, 4, "pcity")
    charts = sorted(dc["card_id"] for dc in mb.dashboards[4]["dashcards"])
    p = build(svc, alice, "propose_remove_filter", filter_names=["city"])
    assert public(p)["new"] == "Filters: none" and "charts stay" in public(p)["warnings"][0]
    assert [x["name"] for x in mb.dashboards[4]["parameters"]] == ["City"]  # nothing changed yet
    svc.approve(alice, p["id"])
    assert mb.dashboards[4]["parameters"] == [] and not links(mb, 4, "pcity")
    assert sorted(dc["card_id"] for dc in mb.dashboards[4]["dashcards"]) == charts  # every chart is still there
    svc.undo(alice, p["id"])
    assert [x["name"] for x in mb.dashboards[4]["parameters"]] == ["City"] and links(mb, 4, "pcity") == before


@pytest.mark.parametrize("names, words", [(["Region"], "No filter called 'Region'"), ([], "Which filters")])
def test_remove_filter_refusals(svc, mb, alice, names, words):
    assert words in expect(400, build, svc, alice, "propose_remove_filter", filter_names=names)
    assert not mb.writes


RENAME_REFUSALS = {
    "no such tab": ([{"what": "tab", "name": "Sales", "new_name": "X"}], 'the tabs are: "Tab 1" (1st)'),
    # never by number: "2" could be the 2nd tab ("Tab 1") or the one called "Tab 2", the reported mix-up
    "by number": ([{"what": "tab", "name": "2", "new_name": "X"}], "Use the tab's exact name"),
    "duplicate": ([{"what": "tab", "name": "Tab 1", "new_name": "trends"}], "same name"),
    "chart": ([{"what": "chart", "name": "Revenue", "new_name": "X"}], "propose_change"),
    "nothing": ([], "Nothing to rename"),
    "no new name": ([{"what": "tab", "name": "Tab 1", "new_name": " "}], "What should"),
}


@pytest.mark.parametrize("name", RENAME_REFUSALS)
def test_rename_refusals_create_nothing(svc, mb, alice, name):
    _two_tabs(mb)
    renames, words = RENAME_REFUSALS[name]
    assert words in expect(400, build, svc, alice, "propose_rename", renames=renames)
    assert set(mb.dashboards) == {4, 6} and not mb.writes


def test_heading_at_the_top_pushes_charts_down_and_undo_removes_it(svc, mb, alice):
    before = {c: mb.place(4, c) for c in (41, 42, 50)}
    p = build(svc, alice, "propose_add_text", text="Sales at a glance")
    svc.approve(alice, p["id"])
    box = next(dc for dc in mb.dashboards[4]["dashcards"] if dc["card_id"] is None)
    assert box["visualization_settings"]["text"] == "Sales at a glance"
    assert box["visualization_settings"]["virtual_card"]["display"] == "heading" and box["row"] == 0
    assert all(mb.place(4, c)[0] == before[c][0] + 1 for c in before)
    svc.undo(alice, p["id"])
    assert all(dc["card_id"] for dc in mb.dashboards[4]["dashcards"]) and {c: mb.place(4, c) for c in before} == before


def test_text_box_at_the_bottom(svc, mb, alice):
    p = build(svc, alice, "propose_add_text", text="Numbers are in rupees.", style="text", position="bottom")
    svc.approve(alice, p["id"])
    box = next(dc for dc in mb.dashboards[4]["dashcards"] if dc["card_id"] is None)
    assert box["row"] == 12 and box["visualization_settings"]["virtual_card"]["display"] == "text"


def test_stale_dashboard_blocks_approve_and_undo(svc, mb, alice):
    p = build(svc, alice, "propose_add_text", text="Hello")
    mb.dashboards[4]["parameters"].append({"id": "x", "name": "Someone else's", "slug": "x", "type": "string/="})
    expect(409, svc.approve, alice, p["id"])
    mb.dashboards[4]["parameters"].pop()
    p2 = build(svc, alice, "propose_add_text", text="Hello")
    svc.approve(alice, p2["id"])
    mb.dashboards[4]["dashcards"][0]["row"] += 10
    expect(409, svc.undo, alice, p2["id"])


# ---------------------------------------------------------------- new chart from scratch
def test_new_chart_is_built_test_run_and_wired_to_matching_filters(svc, store, mb, alice):
    q = {"metric": "sum", "column": "amount", "group_by": ["payment_mode"]}
    p = build(svc, alice, "propose_new_chart", title="Amount by payment mode", display="pie", table="orders", query=q)
    card = mb.cards[p["new_card_id"]]
    assert (
        native_sql(card) is None
        and mbql.describe(mbql.read(card["dataset_query"], FIELDS)) == "Sum of amount by payment_mode"
    )
    assert card["visualization_settings"] == {"pie.dimension": "payment_mode", "pie.metric": "sum"}
    assert card["collection_id"] == 5 and ("POST", f"/api/card/{card['id']}/query") in mb.log
    assert card["id"] in mb.card_ids(p["draft_id"]) and card["id"] not in mb.card_ids(4)
    svc.approve(alice, p["id"])
    assert card["id"] in mb.card_ids(4) and p["draft_id"] not in mb.dashboards
    assert links(mb, 4, "pcity")[card["id"]][1][1] == 73  # the City filter reaches the new chart
    svc.undo(alice, p["id"])
    assert card["id"] not in mb.cards and card["id"] not in mb.card_ids(4)


def test_rejecting_a_new_chart_deletes_it(svc, mb, alice):
    p = build(svc, alice, "propose_new_chart", title="Orders", display="bar", table="orders", query=COUNT)
    svc.reject(alice, p["id"])
    assert set(mb.cards) == {41, 42, 50} and set(mb.dashboards) == {4, 6}


def test_new_chart_mistakes_are_explained(svc, mb, alice):
    assert "Unknown table" in expect(
        400, build, svc, alice, "propose_new_chart", title="x", display="bar", table="users", query=COUNT
    )
    assert "Unknown column" in expect(
        400,
        build,
        svc,
        alice,
        "propose_new_chart",
        title="x",
        display="bar",
        table="orders",
        query={"metric": "sum", "column": "price"},
    )
    assert "chart type" in expect(
        400, build, svc, alice, "propose_new_chart", title="x", display="map3d", table="orders", query=COUNT
    )
    assert not mb.writes


# ---------------------------------------------------------------- new dashboard from scratch
CHARTS = [
    {"title": "Orders by mode", "display": "bar", "table": "orders", "query": COUNT},
    {"title": "Amount by month", "display": "line", "table": "orders",
     "query": {"metric": "sum", "column": "amount", "group_by": [{"column": "created_at", "unit": "month"}]}},
    {"title": "Total amount", "display": "scalar", "table": "orders", "query": {"metric": "sum", "column": "amount"}},
]  # fmt: skip


def test_new_dashboard_preview_approve_undo(svc, store, mb, alice, bob):
    p = build(
        svc, alice, "propose_new_dashboard", name="Payments", charts=CHARTS, heading="Payments overview",
        filters=[{"column": "city"}, {"column": "created_at", "label": "Order date"}],
    )  # fmt: skip
    did = p["new_dashboard_id"]
    dash = mb.dashboards[did]
    assert dash["name"] == "Payments" and dash["collection_id"] == 5 and p["draft_id"] == did
    assert [x["name"] for x in dash["parameters"]] == ["City", "Order date"]
    charts = [dc for dc in dash["dashcards"] if dc["card_id"]]
    assert [mb.cards[dc["card_id"]]["name"] for dc in charts] == [c["title"] for c in CHARTS]
    assert [(dc["col"], dc["size_x"]) for dc in charts] == [(0, 12), (12, 12), (0, 24)]  # last odd chart is full width
    assert all(len(dc["parameter_mappings"]) == 2 for dc in charts)
    assert svc.embed_token(alice, "dashboard", did)
    expect(403, svc.embed_token, bob, "dashboard", did)
    assert did not in [d["id"] for d in svc.dashboards(alice)]
    svc.approve(alice, p["id"])
    assert did in [d["id"] for d in svc.dashboards(alice)] and did in mb.dashboards
    svc.undo(alice, p["id"])
    assert did not in mb.dashboards and did not in [d["id"] for d in svc.dashboards(alice)]
    assert set(mb.cards) == {41, 42, 50}


def test_rejecting_a_new_dashboard_deletes_it_and_its_charts(svc, mb, alice):
    p = build(svc, alice, "propose_new_dashboard", name="Payments", charts=CHARTS[:1])
    svc.reject(alice, p["id"])
    assert set(mb.dashboards) == {4, 6} and set(mb.cards) == {41, 42, 50}


def test_new_dashboard_refusals(svc, mb, alice):
    assert "at least one" in expect(400, build, svc, alice, "propose_new_dashboard", name="Empty", charts=[])
    assert "At most" in expect(400, build, svc, alice, "propose_new_dashboard", name="Big", charts=CHARTS * 3)
    bad = [dict(CHARTS[0], query={"metric": "avg", "column": "city"})]
    assert "not a number" in expect(400, build, svc, alice, "propose_new_dashboard", name="Bad", charts=bad)
    expect(403, svc.propose_tool, alice, 6, "propose_new_dashboard", {"name": "x", "charts": CHARTS})
    assert not mb.writes


# ---------------------------------------------------------------- through the Gemini loop
def test_gemini_reads_tables_then_adds_a_tab(svc, store, mb, alice):
    script = [
        call("get_tables"),
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Trends"}}]),
        Turn(text="unused"),
    ]
    out, model = run_agent(svc, store, alice, 4, script, "add a tab called Trends", version="v2")
    tables = model.results[0][0]["response"]["tables"]
    assert tables[0]["table"] == "orders" and {"name": "created_at", "kind": "date"} in tables[0]["columns"]
    assert out["proposal"]["kind"] == "dashboard_edit" and "Trends" in out["proposal"]["new"]
    names = {d["name"] for d in model.declarations}
    assert {"propose_add_filter", "propose_new_dashboard", "propose_add_text"} <= names


def test_gemini_new_dashboard_error_goes_back_to_gemini(svc, store, mb, alice):
    script = [
        Turn(calls=[{"name": "propose_new_dashboard", "args": {"name": "Marketing", "charts": []}}]),
        Turn(text="What should it show?"),
    ]
    out, model = run_agent(svc, store, alice, 4, script, "build me a new dashboard for marketing", version="v1")
    assert "at least one" in model.results[0][0]["response"]["error"] and out["proposal"] is None


def test_a_new_filter_is_shown_in_the_embedded_dashboard(svc, mb, alice):
    """An embedded dashboard hides filters that are not allowed for embedding: a new one must be allowed too."""
    svc.embed_token(alice, "dashboard", 4)  # the dashboard is open before the change
    p = build(svc, alice, "propose_add_filter", column="payment_mode", label="Payment mode")
    svc.approve(alice, p["id"])
    mb.embedding_calls.clear()
    svc.embed_token(alice, "dashboard", 4)  # the page reloads the dashboard after Approve
    assert mb.embedding_calls[-1][2]["embedding_params"] == {"city": "enabled", "payment_mode": "enabled"}
    mb.embedding_calls.clear()
    svc.embed_token(alice, "dashboard", 4)  # nothing changed since: not published again
    assert not mb.embedding_calls


def test_a_date_filter_named_unlike_its_column_connects_to_the_only_date_column(svc, mb, alice):
    mb.dashboards[4]["parameters"].append(
        {"id": "pdate", "name": "Order Date", "slug": "order_date", "type": "date/all-options"}
    )
    p = build(svc, alice, "propose_connect_filter", filter_name="Order Date")
    assert p["edit"]["column"]["name"] == "created_at"


# ---------------------------------------------------------------- every table the user may see in Metabase
CUSTOMERS = [{"id": 90, "name": "customer_state", "base_type": "type/Text"},
             {"id": 91, "name": "signup_date", "base_type": "type/Date"}]  # fmt: skip


@pytest.fixture
def more_tables(mb):
    mb.metadata["tables"] += [
        {"id": 20, "name": "customers", "schema": "kaggle", "fields": CUSTOMERS},
        {"id": 21, "name": "payroll", "schema": "public", "visibility_type": "hidden", "fields": CUSTOMERS},
    ]
    return mb


def test_a_new_chart_may_use_any_table_metabase_shows(svc, more_tables, alice):
    q = {"metric": "count", "group_by": ["customer_state"]}
    for name in ("kaggle.customers", "customers"):  # its full name, or its plain one when no other has it
        p = build(svc, alice, "propose_new_chart", title="Customers by state", display="bar", table=name, query=q)
        assert p["table_id"] == 20 and p["database_id"] == 2
        svc.reject(alice, p["id"])
    assert "Unknown table 'payroll'" in expect(  # hidden by the Metabase admin
        400, build, svc, alice, "propose_new_chart", title="x", display="bar", table="payroll", query=q
    )


def test_get_tables_lists_every_visible_table_and_the_dashboards_own(svc, more_tables, alice):
    ctx = svc.context(alice, [4])
    out = tools.run_tool(ctx, "get_tables", {"dashboard_id": 4})
    assert [t["table"] for t in out["tables"]] == ["orders", "kaggle.customers"]
    assert out["on_this_dashboard"] == ["orders"]


def test_a_new_filter_stays_on_the_tables_the_charts_read(svc, more_tables, alice):
    """A filter on a table no chart reads would connect to nothing: it is refused, not guessed."""
    assert "only use a table the charts read" in expect(
        400, build, svc, alice, "propose_add_filter", column="customer_state", table="kaggle.customers"
    )


def test_the_same_table_name_in_two_databases_is_told_apart(svc, more_tables, alice):
    more_tables.databases.append({"id": 3, "name": "Warehouse", "engine": "postgres", "default_schema": "public"})
    ctx = svc.context(alice, [4])
    names = [t["table"] for t in tools.run_tool(ctx, "get_tables", {"dashboard_id": 4})["tables"]]
    assert "Analytics DB: orders" in names and "Warehouse: orders" in names  # the fake answers the same tables


def test_metabases_demo_database_is_only_offered_when_the_dashboard_uses_it(svc, more_tables, alice):
    more_tables.databases.append({"id": 1, "name": "Sample Database", "engine": "h2", "is_sample": True})
    ctx = svc.context(alice, [4])
    assert all(":" not in t["table"] for t in tools.run_tool(ctx, "get_tables", {"dashboard_id": 4})["tables"])


# ---------------------------------------------------------------- names come from the user (the reported chat)
def _three_tabs(mb):
    """The reported dashboard: Overview, Tab 1, Tab 2 (as the assistant had named them)."""
    _two_tabs(mb)
    mb.dashboards[4]["tabs"] = [{"id": 7, "name": "Overview", "position": 0}, {"id": 8, "name": "Tab 1", "position": 1},
                                {"id": 9, "name": "Tab 2", "position": 2}]  # fmt: skip


def test_two_tabs_without_names_are_asked_for_not_invented(svc, store, mb, alice):
    """Reported: "add two tabs with no charts on it" -> tabs "Tab 1" and "Tab 2", never asked."""
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Tab 1"}},
                    {"name": "propose_add_tab", "args": {"name": "Tab 2"}}]),
        Turn(text="What should the two new tabs be called?"),
    ], "can you please add two tabs with no charts on it ?")  # fmt: skip
    errors = [r["response"].get("error", "") for r in model.results[0]]
    assert all("Names come from the user" in e for e in errors)
    assert res["proposal"] is None and not mb.writes


@pytest.mark.parametrize("said", [
    "add two tabs Sales and Ops",
    "add a tab, call it whatever you like",  # left to the assistant
    "add 2 tabs, you choose the names",
])  # fmt: skip
def test_named_or_left_to_the_assistant_tabs_are_made(svc, store, mb, alice, said):
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Sales"}},
                    {"name": "propose_add_tab", "args": {"name": "Ops"}}]),
        Turn(text="ok"),
    ], said)  # fmt: skip
    assert res["proposal"] is not None


def test_a_yes_to_suggested_tab_names_counts_as_the_users(svc, store, mb, alice):
    store.add_message(alice, 4, "user", "add a tab")
    store.add_message(alice, 4, "assistant", "What should it be called? Maybe Customer Insights?")
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Customer Insights"}}]), Turn(text="ok"),
    ], "yes")  # fmt: skip
    assert res["proposal"]["edit"]["name"] == "Customer Insights"


def test_the_current_charts_tab_gets_the_users_name(svc, store, mb, alice):
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Ops", "first_tab_name": "Sales"}}]), Turn(text="ok"),
    ], "add a tab Ops, and call the current one Sales")  # fmt: skip
    svc.approve(alice, res["proposal"]["id"])
    assert [t["name"] for t in mb.dashboards[4]["tabs"]] == ["Sales", "Ops"]


def test_a_rename_by_number_is_refused_with_each_tabs_name_and_place(svc, store, mb, alice):
    """Reported: "1" and "2" were taken as positions, so Overview and Tab 1 were renamed instead of Tab 1 and Tab 2."""
    _three_tabs(mb)
    store.add_message(alice, 4, "user", "suggest charts for both tabs")
    store.add_message(alice, 4, "assistant", "For Tab 1 (Customer & Geographic Insights): ...\n"
                                             "For Tab 2 (Product & Shipping Operations): ...")  # fmt: skip
    wrong = [{"what": "tab", "name": "1", "new_name": "Customer & Geographic Insights"},
             {"what": "tab", "name": "2", "new_name": "Product & Shipping Operations"}]  # fmt: skip
    right = [{"what": "tab", "name": "Tab 1", "new_name": "Customer & Geographic Insights"},
             {"what": "tab", "name": "Tab 2", "new_name": "Product & Shipping Operations"}]  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [
        call("propose_rename", renames=wrong), call("propose_rename", renames=right), Turn(text="ok"),
    ], "add suggested names to both tabs respectively")  # fmt: skip
    assert '"Overview" (1st), "Tab 1" (2nd), "Tab 2" (3rd)' in model.results[0][0]["response"]["error"]
    svc.approve(alice, res["proposal"]["id"])
    names = [t["name"] for t in mb.dashboards[4]["tabs"]]
    assert names == ["Overview", "Customer & Geographic Insights", "Product & Shipping Operations"]


def test_an_invented_new_tab_name_is_refused(svc, store, mb, alice):
    _three_tabs(mb)
    res, model = run_agent(svc, store, alice, 4, [
        call("propose_rename", renames=[{"what": "tab", "name": "Tab 1", "new_name": "Customer Insights"}]),
        Turn(text="What should Tab 1 be called?"),
    ], "rename Tab 1")  # fmt: skip
    assert "Names come from the user" in model.results[0][0]["response"]["error"] and res["proposal"] is None


def test_a_yes_to_charts_for_named_tabs_also_names_the_tabs(svc, store, mb, alice):
    """Reported: the reply offered "Tab 1 (Customer Insights)"; "yes please" built the charts and left the names."""
    _three_tabs(mb)
    store.add_message(alice, 4, "user", "suggest charts for both tabs")
    store.add_message(
        alice,
        4,
        "assistant",
        "**For Tab 1 (Customer Insights):**\n1. **Revenue by city**\n"
        "**For Tab 2 (Shipping):**\n1. **Orders by payment**\nShall I add them?",
    )
    chart = {"table": "orders", "display": "bar", "title": "Revenue by city", "tab": "Tab 1",
             "query": {"metric": "sum", "column": "amount", "group_by": ["city"]}}  # fmt: skip
    renames = [{"what": "tab", "name": "Tab 1", "new_name": "Customer Insights"},
               {"what": "tab", "name": "Tab 2", "new_name": "Shipping"}]  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [
        call("propose_new_chart", **chart), call("propose_rename", renames=renames), Turn(text="ok"),
    ], "yes please")  # fmt: skip
    assert '"Tab 1" -> "Customer Insights"' in model.results[0][0]["response"]["todo"]
    assert res["proposal"]["kind"] == "bundle" and len(res["proposal"]["items"]) == 2


def test_offered_tab_names_left_out_are_said_in_the_reply(svc, store, mb, alice):
    _three_tabs(mb)
    store.add_message(alice, 4, "user", "suggest charts for both tabs")
    store.add_message(alice, 4, "assistant", "For Tab 1 (Customer Insights): Orders by city. Add it?")
    chart = {"table": "orders", "display": "bar", "title": "Orders by city", "tab": "Tab 1",
             "query": {"metric": "count", "group_by": ["city"]}}  # fmt: skip
    res, _ = run_agent(svc, store, alice, 4, [
        call("propose_new_chart", **chart), Turn(text="Here it is."), Turn(text="Here it is."),
    ], "yes")  # fmt: skip
    assert 'the tab names Tab 1 -> "Customer Insights"' in res["reply"]


def test_offered_names_need_a_yes_and_skip_chart_counts():
    from app.ai.agent import offered_names

    reply = "Tab 1 (Customer Insights), Overview (all current charts), Tab 2 (empty), Sales (3 charts)"
    tabs = ["Overview", "Tab 1", "Tab 2", "Sales"]
    assert offered_names(reply, "yes", tabs) == {"Tab 1": "Customer Insights"}
    assert offered_names(reply, "what about the filters?", tabs) == {}


# ---------------------------------------------------------------- BUG-47: the same table name in two schemas
@pytest.fixture
def twin_orders(mb):
    """Dashboard 4 reads the default schema's 'orders' (id 9). Another data set has its own kaggle.orders."""
    mb.metadata["tables"] += [
        {"id": 22, "name": "orders", "schema": "kaggle", "fields": [dict(f, id=f["id"] + 100) for f in FIELDS]},
        {"id": 20, "name": "customers", "schema": "kaggle", "fields": CUSTOMERS},
    ]
    return mb


def test_a_new_chart_uses_the_orders_table_the_dashboard_uses_not_its_namesake(svc, store, twin_orders, alice):
    """Reported (QA T136): on the Kaggle dashboard a new tile counted the demo 'orders' table."""
    q = {"metric": "count"}
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Orders", "display": "scalar",
                                                           "table": "kaggle.orders", "query": q}}]),
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Orders", "display": "scalar",
                                                           "table": "orders", "query": q}}]),
        Turn(text="Here it is."),
    ], "add a number tile with the total orders")  # fmt: skip
    err = model.results[0][0]["response"]["error"]
    assert "not the table this dashboard uses" in err and '"orders"' in err
    assert res["proposal"]["table_id"] == 9
    svc.reject(alice, res["proposal"]["id"])
    # the user asked for the other data set by name: allowed
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Kaggle orders", "display": "scalar",
                                                           "table": "kaggle.orders", "query": q}}]),
        Turn(text="ok"),
    ], "add a tile counting the kaggle orders")  # fmt: skip
    assert res["proposal"]["table_id"] == 22


def test_a_join_by_bare_name_stays_in_the_charts_own_schema(svc, twin_orders, alice):
    ctx = svc.context(alice, [4])
    from app.ai.tools import tables

    assert tables.lookup(ctx, 2, 20)("orders")["table_id"] == 22  # from kaggle.customers: kaggle.orders
    assert tables.lookup(ctx, 2, 9)("customers")["table_id"] == 20  # only one customers: found anywhere
    assert tables.lookup(ctx, 2, 22)("orders")["table_id"] == 22
    assert tables.lookup(ctx, 2)("orders")["table_id"] == 9  # no chart table given: the name as written


# ---------------------------------------------------------------- BUG-50: "revenue" from a catalogue table
@pytest.fixture
def shop(mb):
    """products is a list (order_items points to it); orders points to customers, so it is an order table."""
    mb.metadata["tables"][0]["fields"] = FIELDS + [
        {"id": 77, "name": "customer_id", "base_type": "type/Integer", "fk_target_field_id": 80}]
    mb.metadata["tables"] += [
        {"id": 30, "name": "products", "fields": [
            {"id": 300, "name": "id", "base_type": "type/Integer", "semantic_type": "type/PK"},
            {"id": 301, "name": "category", "base_type": "type/Text"},
            {"id": 302, "name": "price", "base_type": "type/Decimal"}]},
        {"id": 31, "name": "order_items", "fields": [
            {"id": 310, "name": "order_id", "base_type": "type/Integer", "fk_target_field_id": 72},
            {"id": 311, "name": "product_id", "base_type": "type/Integer", "fk_target_field_id": 300},
            {"id": 312, "name": "quantity", "base_type": "type/Integer"},
            {"id": 313, "name": "unit_price", "base_type": "type/Decimal"}]},
        {"id": 32, "name": "customers", "fields": [{"id": 80, "name": "id", "base_type": "type/Integer"}]},
    ]  # fmt: skip
    return mb


def _new_chart(svc, store, alice, said, table, query, title="Revenue by category"):
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": title, "display": "bar", "table": table,
                                                           "query": query}}]),
        Turn(text="ok"),
    ], said)  # fmt: skip
    if res["proposal"]:
        svc.reject(alice, res["proposal"]["id"])
    return res["proposal"], model.results[0][0]["response"].get("error") if model.results else None


def test_revenue_is_never_a_sum_of_catalogue_prices(svc, store, shop, alice):
    """Reported (QA T152): "revenue by product category" summed products.price."""
    by_cat = {"metric": "sum", "column": "price", "group_by": ["category"]}
    p, err = _new_chart(svc, store, alice, "add a chart of revenue by product category", "products", by_cat)
    assert p is None and "list table" in err and '"order_items"' in err and '"formula"' in err
    # the same through a join from the sales table: the joined catalogue price is refused too
    joined = {"metric": "sum", "column": "products.price", "group_by": ["products.category"],
              "joins": [{"table": "products", "left": "product_id", "right": "id"}]}  # fmt: skip
    p, err = _new_chart(svc, store, alice, "sales by category please", "order_items", joined)
    assert p is None and "list table" in err
    # the sales table's unit price alone ignores quantity: refused, with the formula that builds it
    per_unit = dict(joined, column="unit_price")
    p, err = _new_chart(svc, store, alice, "sales by category please", "order_items", per_unit)
    assert p is None and "quantity × unit_price" in err and '"formula": "quantity * unit_price"' in err
    calc = {k: v for k, v in joined.items() if k != "column"} | {"formula": "quantity * unit_price", "label": "Sales"}
    p, err = _new_chart(svc, store, alice, "sales by category please", "order_items", calc)
    assert p is not None and err is None
    # units sold, or a line total, is a fair sum
    p, err = _new_chart(svc, store, alice, "units sold by category", "order_items", dict(joined, column="quantity"),
                        title="Units sold by category")  # fmt: skip
    assert p is not None and err is None


def test_catalogue_sums_without_a_sales_word_and_order_totals_are_left_alone(svc, store, shop, alice):
    by_cat = {"metric": "sum", "column": "price", "group_by": ["category"]}
    p, _ = _new_chart(svc, store, alice, "total list price of the catalogue by category", "products", by_cat,
                      title="Catalogue value by category")  # fmt: skip
    assert p is not None
    by_city = {"metric": "sum", "column": "amount", "group_by": ["city"]}  # orders points to customers
    p, _ = _new_chart(svc, store, alice, "revenue by city", "orders", by_city, title="Revenue by city")
    assert p is not None
    avg = {"metric": "avg", "column": "price", "group_by": ["category"]}  # an average price is a fair question
    p, _ = _new_chart(svc, store, alice, "average selling price by category", "products", avg, title="Avg price")
    assert p is not None


def test_without_sql_rights_a_calculated_revenue_is_built_with_a_formula(svc, store, shop, alice):
    """Live (dashboard 523): "revenue by category" was refused as needing SQL. Quantity × unit price is a formula in
    the query builder: no SQL rights needed, and Metabase gets a custom expression inside the sum."""
    shop.rights = {1: {"view-data": "unrestricted", "create-queries": "query-builder"}}
    calc = {"metric": "sum", "formula": "quantity * unit_price", "label": "Revenue", "group_by": ["products.category"],
            "joins": [{"table": "products", "left": "product_id", "right": "id"}]}  # fmt: skip
    p, err = _new_chart(svc, store, alice, "revenue by category", "order_items", calc)
    assert p is not None and err is None
    assert "Sum of quantity × unit_price" in p["new"] and 'named "Revenue"' in p["new"]


def test_the_sql_route_needs_no_sql_chart_on_this_dashboard(svc, store, shop, alice):
    """Live re-test: the SQL route named a SQL chart of another dashboard, and the model then failed. Live again
    (Kaggle data): late deliveries were offered in SQL, then refused, on a dashboard with no SQL chart. A new SQL
    chart is now made from scratch; never a copy of another dashboard's chart."""
    shop.dashboards[4]["dashcards"] = [dc for dc in shop.dashboards[4]["dashcards"] if dc.get("card_id") == 50]
    shop.dashboards[6]["dashcards"] = [fakes.dashcard(9, 42)]  # a SQL chart, but on another dashboard
    month = {"metric": "count", "group_by": [{"column": "created_at", "unit": "month"}]}
    p, err = _new_chart(svc, store, alice, "late orders per month", "orders", month, title="Late orders per month")
    assert p is None and "propose_new_sql_chart" in err and "propose_duplicate_chart" not in err


def test_without_sql_rights_the_sql_route_is_said_plainly(svc, store, shop, alice):
    shop.dashboards[4]["dashcards"] = [dc for dc in shop.dashboards[4]["dashcards"] if dc.get("card_id") == 50]
    shop.databases[0]["native_permissions"] = "none"
    month = {"metric": "count", "group_by": [{"column": "created_at", "unit": "month"}]}
    p, err = _new_chart(svc, store, alice, "late orders per month", "orders", month, title="Late orders per month")
    assert p is None and "Do NOT build a different measure" in err and "propose_new_sql_chart" not in err


def test_after_a_refused_revenue_no_other_chart_stands_in_for_it(svc, store, shop, alice):
    """Live re-test: after "revenue" was refused, the model proposed "Quantity Sold by Product Category"."""
    shop.rights = {1: {"view-data": "unrestricted", "create-queries": "query-builder"}}
    joined = {"metric": "sum", "column": "unit_price", "group_by": ["products.category"],
              "joins": [{"table": "products", "left": "product_id", "right": "id"}]}  # fmt: skip
    units = dict(joined, column="quantity")
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Revenue by category", "display": "bar",
                                                           "table": "order_items", "query": joined}}]),
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Quantity sold by category", "display": "bar",
                                                           "table": "order_items", "query": units}}]),
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Revenue by category", "display": "bar",
                                                           "table": "order_items", "query": units}}]),
        Turn(text="Revenue cannot be calculated with your data access here. Would units sold by category help?"),
    ], "add a chart of revenue by product category")  # fmt: skip
    errors = [r[0]["response"].get("error") or "" for r in model.results]
    assert "quantity × unit_price" in errors[0] and '"formula"' in errors[0]
    assert "Do not propose a different chart" in errors[1] and "counts units, not money" in errors[2]
    assert res["proposal"] is None and "Would units sold" in res["reply"]
    # asked for plainly, units sold is fine
    p, err = _new_chart(svc, store, alice, "add a chart of units sold by category", "order_items", units,
                        title="Units sold by category")  # fmt: skip
    assert p is not None and err is None


def test_a_new_date_filter_default_is_the_period_named_and_shown_in_words(svc, store, mb, alice):
    """BUG-38 live re-test: the value was right but the preview read "Default: past12months"."""
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_filter", "args": {"column": "created_at", "label": "Order Date",
                                                            "default": "lastyear"}}]),
        Turn(calls=[{"name": "propose_add_filter", "args": {"column": "created_at", "label": "Order Date",
                                                            "default": "past12months"}}]),
        Turn(text="ok"),
    ], "add an order date filter with the default set to the last 12 months")  # fmt: skip
    assert "asked for the last 12 months" in model.results[0][0]["response"]["error"]
    p = res["proposal"]
    assert p["edit"]["param"]["default"] == "past12months" and "Default: the last 12 months" in p["new"]


# ---------------------------------------------------------------- BUG-42: two measures in one chart
T98 = "add a chart comparing order count and revenue per month in one chart, revenue as a line and orders as bars"


def test_two_measures_asked_in_one_chart_are_both_built(svc, store, mb, alice):
    """QA T98/T155: built with the order count only, under the title "Monthly Orders and Revenue"."""
    one = {"metric": "count", "group_by": [{"column": "created_at", "unit": "month"}]}
    both = dict(one, more=[{"metric": "sum", "column": "amount", "as": "line"}], **{"as": "bar"})
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Monthly Orders and Revenue", "display": "bar",
                                                           "table": "orders", "query": one}}]),
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Monthly Orders and Revenue", "display": "combo",
                                                           "table": "orders", "query": both}}]),
        Turn(text="ok"),
    ], T98)  # fmt: skip
    assert "builds only one measure" in model.results[0][0]["response"]["error"]
    p = res["proposal"]
    assert "Count of rows (as bar) and Sum of amount (as line) by created_at (month)" in p["new"]
    draft = mb.cards[p["draft_id"]] if p.get("draft_id") in mb.cards else None
    made = draft or next(c for c in mb.cards.values() if c.get("name") == "Monthly Orders and Revenue")
    assert [a[0] for a in made["dataset_query"]["stages"][0]["aggregation"]] == ["count", "sum"]
    assert made["display"] == "combo" and made["visualization_settings"]["series_settings"] == {
        "count": {"display": "bar"}, "sum": {"display": "line"}}  # fmt: skip
    svc.reject(alice, p["id"])


@pytest.mark.parametrize("said, title, ok", [
    ("add two charts: orders per month and revenue per month", "Orders per month", True),  # separate charts
    ("add a chart of orders by city and payment mode", "Orders by City and Payment Mode", True),  # one measure
    ("show orders and revenue per month in one chart", "Orders per month", False),
    ("add a chart of orders per month", "Orders vs Revenue", False),  # the title claims a second measure
])  # fmt: skip
def test_one_measure_is_refused_only_when_two_were_asked_for_one_chart(svc, store, mb, alice, said, title, ok):
    one = {"metric": "count", "group_by": [{"column": "created_at", "unit": "month"}]}
    p, err = _new_chart(svc, store, alice, said, "orders", one, title=title)
    assert (p is not None) == ok, err
    if not ok:
        assert '"more"' in err and "do not drop it quietly" in err


def test_a_changed_chart_keeps_both_measures_asked_for(svc, store, mb, alice):
    """The same rule on an existing chart; its own name ("Avg by city") is not read as the request."""
    avg = {"metric": "avg", "column": "amount", "group_by": ["city"]}
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": avg}}]),
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": dict(avg, more=[{"metric": "count"}])}}]),
        Turn(text="ok"),
    ], "in Avg by city show the average amount and the orders together")  # fmt: skip
    assert "builds only one measure" in model.results[0][0]["response"]["error"]
    assert "Average of amount and Count of rows by city" in res["proposal"]["new"]
    svc.reject(alice, res["proposal"]["id"])


def test_a_chart_named_with_two_measures_is_not_read_as_the_request(svc, store, mb, alice):
    mb.cards[50]["name"] = "Orders and Revenue"
    avg = {"metric": "avg", "column": "amount", "group_by": ["city"], "limit": 5,
           "sort": {"by": "metric", "direction": "desc"}}  # fmt: skip
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_query", "args": {"chart_id": 50, "query": avg}}]), Turn(text="ok"),
    ], "in Orders and Revenue together show only the top 5 cities")  # fmt: skip
    assert res["proposal"] is not None
    svc.reject(alice, res["proposal"]["id"])


def test_a_table_written_inside_the_query_is_the_charts_table(svc, store, shop, alice):
    """BUG-42 live re-test: the model put "table" inside "query" and was told "Unknown table 'None'"."""
    q = {"table": "orders", "metric": "count", "group_by": [{"column": "created_at", "unit": "month"}]}
    p, err = _new_chart(svc, store, alice, "add a chart of orders per month", None, q, title="Orders per month")
    assert p is not None and err is None
    p, err = _new_chart(svc, store, alice, "add a chart of orders per month", None,
                        {"metric": "count", "group_by": ["city"]}, title="Orders")  # fmt: skip
    assert p is None and 'needs "table" (beside "query"' in err and "'None'" not in err


def _new_ids(mb):
    """What Metabase does when an Undo re-adds cards and tabs: the same cards and tabs come back with new ids."""
    d = mb.dashboards[4]
    tabs = {t["id"]: t["id"] + 500 for t in d.get("tabs") or []}
    for t in d.get("tabs") or []:
        t["id"] = tabs[t["id"]]
    for dc in d["dashcards"]:
        dc["id"] += 1000
        dc["dashboard_tab_id"] = tabs.get(dc.get("dashboard_tab_id"), dc.get("dashboard_tab_id"))


@pytest.mark.parametrize("tool, args", [
    ("propose_rename", {"renames": [{"what": "tab", "name": "Tab 1", "new_name": "Sales"}]}),
    ("propose_move_to_tab", {"tab": "Tab 1", "chart_ids": [50]}),
])  # fmt: skip
def test_undo_still_works_when_newer_undos_gave_the_cards_new_ids(svc, mb, alice, tool, args):
    """BUG-53: after the newer changes were undone, Metabase had re-added cards and tabs with new ids, and the
    older change's Undo was refused as "changed again after your update"."""
    _split_tabs(mb)
    p = build(svc, alice, tool, **args)
    svc.approve(alice, p["id"])
    _new_ids(mb)
    assert svc.undo(alice, p["id"])["status"] == "undone"


def test_undo_is_still_refused_after_a_real_newer_edit(svc, mb, alice):
    _split_tabs(mb)
    p = build(svc, alice, "propose_move_to_tab", tab="Tab 1", chart_ids=[50])
    svc.approve(alice, p["id"])
    _new_ids(mb)
    mb.dashboards[4]["dashcards"][0]["col"] += 1  # someone moved a chart
    expect(409, svc.undo, alice, p["id"])


def test_new_charts_asked_at_the_top_go_to_the_top_side_by_side(svc, mb, alice):
    """BUG-16: "add headline numbers at the top" put them at the bottom."""
    chart = {"table": "orders", "display": "scalar", "query": {"metric": "count"}}
    p = build(svc, alice, "propose_new_chart", title="Orders", position="top", **chart)
    assert "at the top" in public(p)["new"]
    svc.approve(alice, p["id"])
    q = build(svc, alice, "propose_new_chart", title="Revenue", position="top",
              **dict(chart, query={"metric": "sum", "column": "amount"}))  # fmt: skip
    svc.approve(alice, q["id"])
    cards = mb.dashboards[4]["dashcards"]
    new = {dc["card_id"]: (dc["row"], dc["col"]) for dc in cards if dc["card_id"] in (p["new_card_id"], q["new_card_id"])}
    assert new[p["new_card_id"]] == (0, 0) and new[q["new_card_id"]] == (0, 12)  # side by side, in order
    others = [dc for dc in cards if dc["card_id"] not in new]
    tall = next(dc["size_y"] for dc in cards if dc["card_id"] == p["new_card_id"])
    assert tall == 4 and min(dc["row"] for dc in others) >= 4  # as tall as the dashboard's charts; the old ones moved down
    from app.changes.layout import overlaps
    assert not any(overlaps(a, b) for i, a in enumerate(cards) for b in cards[i + 1:])


def test_a_new_dashboard_with_tabs_and_a_filter_on_all_of_it(svc, store, mb, alice):
    """BUG-46: "a new dashboard ... with two tabs ... and a filter on all of it" was answered "I can only edit the
    current dashboard"."""
    charts = [dict(CHARTS[0], tab="Orders"), dict(CHARTS[1], tab="Money"), dict(CHARTS[2], tab="Money")]
    p = svc.propose_tool(alice, 4, "propose_new_dashboard", {
        "name": "Payments", "charts": charts, "tabs": ["Orders", "Money"], "filters": [{"column": "city"}]},
        "a new dashboard Payments with two tabs Orders and Money and a city filter on all of it")  # fmt: skip
    dash = mb.dashboards[p["new_dashboard_id"]]
    tab = {t["id"]: t["name"] for t in dash["tabs"]}
    assert [t["name"] for t in dash["tabs"]] == ["Orders", "Money"]
    on = {mb.cards[dc["card_id"]]["name"]: tab[dc["dashboard_tab_id"]] for dc in dash["dashcards"] if dc["card_id"]}
    assert on == {"Orders by mode": "Orders", "Amount by month": "Money", "Total amount": "Money"}
    assert all(len(dc["parameter_mappings"]) == 1 for dc in dash["dashcards"] if dc["card_id"])
    assert "Tabs: Orders, Money" in public(p)["new"]


def test_a_filter_reaches_charts_on_linked_tables_and_names_the_rest(monkeypatch):
    """BUG-37: a state filter "on all charts" connected 3 of 13 and did not say why the others were left out."""
    from app.changes import dashboard as d
    from app.integrations import metabase as mm

    meta = {"tables": [
        {"id": 1, "fields": [{"id": 10, "name": "id"}, {"id": 11, "name": "state"}]},  # customers
        {"id": 2, "fields": [{"id": 20, "name": "order_id"}, {"id": 21, "name": "customer_id", "fk_target_field_id": 10}]},
        {"id": 3, "fields": [{"id": 30, "name": "seller_id"}]},  # no link
    ]}  # fmt: skip
    monkeypatch.setattr(mm, "db_metadata", lambda db: meta)

    def qb(cid, name, table, joins=None):
        stage = {"lib/type": "mbql.stage/mbql", "source-table": table, **({"joins": joins} if joins else {})}
        return {"card": {"id": cid, "name": name, "database_id": 7, "dataset_query": {"stages": [stage]}}}

    joined = [{"alias": "Customers", "stages": [{"source-table": 1}]}]
    dash = {"dashcards": [qb(1, "Customers", 1), qb(2, "Orders", 2), qb(3, "Sellers", 3), qb(4, "Joined", 3, joined),
                          {"card": {"id": 5, "name": "Top SQL", "database_id": 7,
                                    "dataset_query": {"type": "native", "native": {"query": "SELECT 1"}}}}]}  # fmt: skip
    state = {"id": 11, "table_id": 1, "name": "state", "base_type": "type/Text", "kind": "text"}
    yes, no = d.linkable(dash, state, why=True)
    assert yes == ["Customers", "Orders", "Joined"]
    assert no == ["Sellers (its data has no link to the column's table)", "Top SQL (a SQL chart without a {{state}} variable)"]
    via = d.link_target(dash["dashcards"][1]["card"], state, {})
    assert via[1][2]["source-field"] == 21
    assert d.link_target(dash["dashcards"][3]["card"], state)[1][2]["join-alias"] == "Customers"


def test_the_same_new_tab_proposed_twice_keeps_the_last(svc, store, mb, alice):
    """BUG-09 live: "call them Cities and Overview" -> the Cities tab proposed twice in one turn; the preview then
    refused it as "There is already a tab called Cities"."""
    one = {"name": "propose_add_tab", "args": {"name": "Cities", "chart_ids": [50]}}
    two = {"name": "propose_add_tab", "args": {"name": "Cities", "chart_ids": [50], "first_tab_name": "Overview"}}
    res, _ = run_agent(svc, store, alice, 4, [Turn(calls=[one, two]), Turn(text="ok")], "call them Cities and Overview")
    p = res["proposal"]
    assert p and p["kind"] == "dashboard_edit" and p["edit"]["first_tab"] == "Overview"


def test_a_preview_opens_on_the_tab_with_the_change(svc, mb, alice):
    """BUG-10: the embed opens the first tab; a change on Tab 2 showed an unchanged Tab 1 as "After"."""
    _split_tabs(mb)
    p = build(svc, alice, "propose_layout", chart_id=50, action="taller")
    first = min(mb.dashboards[p["draft_id"]]["tabs"], key=lambda t: t["position"])
    assert first["name"] == "Tab 2" and any('opens on the "Tab 2" tab' in w for w in p["warnings"])
    assert [t["name"] for t in sorted(mb.dashboards[4]["tabs"], key=lambda t: t["position"])] == ["Tab 1", "Tab 2"]
    svc.approve(alice, p["id"])  # the live order never changes
    assert [t["name"] for t in sorted(mb.dashboards[4]["tabs"], key=lambda t: t["position"])] == ["Tab 1", "Tab 2"]
    q = build(svc, alice, "propose_layout", chart_id=41, action="taller")  # on the first tab: nothing to say
    assert not any("opens on" in w for w in q.get("warnings") or [])


def test_chart_ids_inside_a_deep_copys_settings_are_not_a_change():
    """BUG-10 live: Metabase keeps "card:1193" inside a dashcard's settings; a deep copy says "card:3301"."""
    from app.changes.drafts import _looks

    def dash(card_id):
        vs = {"visualization": {"columnValuesMapping": {"C": [{"sourceId": f"card:{card_id}"}]}}}
        return {"tabs": [{"id": 1, "name": "A", "position": 0}],
                "dashcards": [{"dashboard_tab_id": 1, "card": {"name": "X"}, "visualization_settings": vs}]}  # fmt: skip

    assert _looks(dash(1193)) == _looks(dash(3301))


def test_a_chart_named_for_late_orders_must_pick_them(svc, mb, alice):
    """v3 live: "Late Orders per Month" counted every order; its explanation said "delivered after the estimate"."""
    month = {"metric": "count", "group_by": [{"column": "created_at", "unit": "month"}]}
    said = expect(400, build, svc, alice, "propose_new_chart", title="Late Orders per Month", display="line",
                  table="orders", query=month)  # fmt: skip
    assert 'says "Late"' in said and "compares two dates" in said
    said = expect(400, build, svc, alice, "propose_new_chart", title="Orders per Month", display="line", table="orders",
                  query=month, explain="orders delivered after the estimated date, delayed ones")  # fmt: skip
    assert "delayed" in said
    assert build(svc, alice, "propose_new_chart", title="Orders per Month", display="line", table="orders", query=month)


def test_a_new_dashboard_filter_can_be_on_a_joined_table(svc, store, shop, alice):
    """v3 live: plan "Filter: Customer state" on charts of orders and reviews that join customers was refused with
    "Unknown column 'customer_state'"."""
    shop.metadata["tables"][-1]["fields"].append({"id": 81, "name": "segment", "base_type": "type/Text"})
    q = {"metric": "count", "group_by": ["customers.segment"],
         "joins": [{"table": "customers", "left": "customer_id", "right": "id"}]}  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_dashboard", "args": {
            "name": "Segments", "charts": [{"title": "Orders by segment", "display": "bar", "table": "orders", "query": q}],
            "filters": [{"column": "segment", "label": "Segment"}]}}]),
        Turn(text="ok"),
    ], "new dashboard: orders by segment, with a segment filter")  # fmt: skip
    assert res["proposal"] is not None, model.results
    dash = shop.dashboards[res["proposal"]["draft_id"]]
    assert dash["parameters"] and dash["dashcards"][0]["parameter_mappings"]


def test_a_chart_the_user_said_yes_to_is_not_a_stand_in_for_a_refused_measure(svc, store, shop, alice):
    """Live (dashboard 523): "yes, please" to three suggested charts; revenue was refused, then "Order Status
    Breakdown" (also suggested) was blocked as if it replaced revenue."""
    shop.rights = {1: {"view-data": "unrestricted", "create-queries": "query-builder"}}
    store.add_message(alice, 4, "user", "suggest a few more charts")
    store.add_message(alice, 4, "assistant", "1. Revenue by category\n2. Orders by payment mode\nShall I build any of these?")
    joined = {"metric": "sum", "column": "unit_price", "group_by": ["products.category"],
              "joins": [{"table": "products", "left": "product_id", "right": "id"}]}  # fmt: skip
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Revenue by category", "display": "bar",
                                                           "table": "order_items", "query": joined}}]),
        Turn(calls=[{"name": "propose_new_chart", "args": {"title": "Orders by payment mode", "display": "pie",
                                                           "table": "orders", "query": COUNT}}]),
        Turn(text="ok"),
    ], "yes, please")  # fmt: skip
    assert "formula" in model.results[0][0]["response"]["error"]
    assert res["proposal"] is not None and "Orders by payment mode" in res["reply"]


def test_query_parts_written_beside_the_query_are_moved_into_it(svc, mb, alice):
    """Live (BUG-62 run): "joins" and "limit" next to "query" made the call fail as bad arguments."""
    out = tools.run_tool(svc.context(alice, [4]), "propose_new_chart", {"dashboard_id": 4, "title": "Top 3 cities by revenue", "display": "bar",
                   "table": "orders", "query": {"metric": "sum", "column": "amount", "group_by": [{"column": "city"}]},
                   "limit": 3, "sort": {"by": "metric", "direction": "desc"}})  # fmt: skip
    assert "error" not in out, out
    assert tools.build.lift_query_keys({"query": {"limit": 5}, "limit": 3})["query"]["limit"] == 5  # inside wins
    assert tools.build.lift_query_keys({"title": "x", "query": {}}) == {"title": "x", "query": {}}


# ---------------------------------------------------------------- a yes to checked offers builds exactly those (BUG-63)
CALC = {"title": "Item value by category", "display": "bar", "table": "order_items", "explain": "Value per category.",
        "query": {"metric": "sum", "formula": "quantity * unit_price", "group_by": ["products.category"],
                  "joins": [{"table": "products", "left": "product_id", "right": "id"}]}}  # fmt: skip
CITY = {"title": "Orders by city", "display": "bar", "table": "orders",
        "query": {"metric": "count", "group_by": ["city"]}}  # fmt: skip


def _offer(svc, store, alice, said, charts):
    res, _ = run_agent(svc, store, alice, 4, [Turn(calls=[{"name": "offer_charts", "args": {"charts": charts}}]),
                                              Turn(text="ok")], said)  # fmt: skip
    store.add_message(alice, 4, "assistant", res["reply"])  # as the chat route saves it
    return res["reply"]


def test_a_yes_builds_the_offered_charts_exactly_without_the_model(svc, store, shop, alice):
    """Live (First Sales): "suggest 2 charts about sales value (quantity times unit price)", then "yes, please":
    the formula was refused as not asked for, and plain price of another table was built instead."""
    reply = _offer(svc, store, alice, "suggest 2 charts about our sales", [CALC, CITY])
    assert "1. **Item value by category**" in reply and "2. **Orders by city**" in reply
    res, model = run_agent(svc, store, alice, 4, [], "yes, please")  # no model turn at all
    assert res["proposal"]["kind"] == "bundle" and len(res["proposal"]["items"]) == 2
    assert "quantity × unit_price" in res["proposal"]["items"][0]["new"]
    assert res["usage"]["model_calls"] == 0  # never asked


def test_only_the_picked_offer_is_built(svc, store, shop, alice):
    _offer(svc, store, alice, "suggest 2 charts about our sales", [CALC, CITY])
    res, _ = run_agent(svc, store, alice, 4, [], "add 2")
    assert res["proposal"]["kind"] == "new_chart" and "Orders by city" in str(res["proposal"])


def test_a_formula_from_the_message_a_yes_answers_is_asked_for(svc, store, shop, alice):
    store.add_message(alice, 4, "user", "a chart of quantity times unit price by category?")
    store.add_message(alice, 4, "assistant", "Shall I add Item value by category, quantity × unit price per category?")
    res, model = run_agent(svc, store, alice, 4, [Turn(calls=[{"name": "propose_new_chart", "args": CALC}]),
                                                  Turn(text="ok")], "yes, please")  # fmt: skip
    assert res["proposal"] and not res["steps"][0]["error"] and "quantity × unit_price" in res["proposal"]["new"]


def test_an_offer_gets_the_same_checks_as_building_it(svc, store, shop, alice):
    """Live (First Sales): asked for "quantity times unit price by product category", the offer "Sales Value by
    Product Category" was a sum of quantity alone."""
    ctx = svc.context(alice, [4])
    ctx.said = "any ideas for charts using quantity times unit price by product category?"
    half = dict(CALC, title="Sales Value by Product Category", query=dict(CALC["query"], formula=None, column="quantity"))
    out = tools.run_tool(ctx, "offer_charts", {"dashboard_id": 4, "charts": [half, CALC]})
    assert out["can_build"] == ["Item value by category"] and out["cannot_build"][0]["title"].startswith("Sales Value")


# ---------------------------------------------------------------- a plan of tabs is not an offer of new charts (live)
TAB_PLAN = ("Here is how I would group them:\n1. **Revenue**: Revenue, Revenue (no variable)\n"
            "2. **Averages**: Avg by city\n\nShall I create these 2 tabs and move the charts onto them?")  # fmt: skip


def test_a_tab_plan_is_shown_as_written_and_a_yes_builds_those_tabs(svc, store, mb, alice):
    """Live (282): "Suggest how to group these charts into 2 or 3 tabs" -> the plan was sent back as unchecked new
    charts and the reply lost it ("Shall I create these 3 tabs ...?" only); "yes" then built the wrong tabs."""
    res, model = run_agent(svc, store, alice, 4, [Turn(text=TAB_PLAN)], "Suggest how to group these charts into 2 tabs")
    assert "1. **Revenue**" in res["reply"] and "2. **Averages**" in res["reply"]
    assert not any(s["tool"] == "check_offer" for s in res["steps"]) and res["usage"]["model_calls"] == 1
    store.add_message(alice, 4, "assistant", res["reply"])
    res, _ = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Averages", "chart_ids": [50],
                                                          "first_tab_name": "Revenue"}}]), Turn(text="ok"),
    ], "yes please")  # fmt: skip
    assert public(res["proposal"])["new"].startswith("Tabs: Revenue (the other charts), Averages (with Avg by city")


def test_a_chart_list_is_kept_when_the_check_drops_it(svc, store, mb, alice):
    offer = ("1. **Orders by city**: count by city, bar\n2. **Orders by mode**: count by payment mode, bar\n\n"
             "Would you like me to add these?")  # fmt: skip
    res, _ = run_agent(svc, store, alice, 4, [Turn(text=offer), Turn(text="Would you like me to add these?")],
                       "what charts could I add?")  # fmt: skip
    assert "1. **Orders by city**" in res["reply"]


def test_a_yes_to_three_tabs_moves_the_charts_and_never_rebuilds_them(svc, store, mb, alice):
    """Live (282): "yes please" to 3 suggested tabs -> every chart was built again as a new chart on its tab."""
    store.add_message(alice, 4, "user", "Suggest how to group these charts into 3 tabs")
    store.add_message(alice, 4, "assistant", "1. **Totals**: Revenue\n2. **Plain**: Revenue (no variable)\n"
                      "3. **Avgs**: Avg by city\n\nShall I create these 3 tabs and move the charts onto them?")  # fmt: skip
    rebuild = {"name": "propose_new_chart", "args": {"title": "Avg by city", "display": "bar", "table": "orders",
                                                     "tab": "Avgs", "query": COUNT}}  # fmt: skip
    a = {"name": "propose_add_tab", "args": {"name": "Plain", "chart_ids": [42], "first_tab_name": "Totals"}}
    b = {"name": "propose_add_tab", "args": {"name": "Avgs", "chart_ids": [50], "first_tab_name": "Totals"}}
    res, model = run_agent(svc, store, alice, 4, [Turn(calls=[rebuild]), Turn(calls=[a, b]), Turn(text="ok")],
                           "yes please")  # fmt: skip
    assert "already on this dashboard (chart 50): move it" in model.results[0][0]["response"]["error"]
    svc.approve(alice, res["proposal"]["id"])
    tabs = {t["id"]: t["name"] for t in mb.dashboards[4]["tabs"]}
    on = {dc["card_id"]: tabs[dc["dashboard_tab_id"]] for dc in mb.dashboards[4]["dashcards"]}
    assert on == {41: "Totals", 42: "Plain", 50: "Avgs"} and set(mb.cards) == {41, 42, 50}  # nothing built again


def test_new_tabs_that_take_every_chart_leave_no_empty_first_tab(svc, store, mb, alice):
    """Live (282): all 10 charts moved onto 3 new tabs, before them an empty "Overview" tab."""
    store.add_message(alice, 4, "user", "Suggest how to group these charts into 3 tabs")
    store.add_message(alice, 4, "assistant", "1. **Totals**: Revenue\n2. **Plain**: Revenue (no variable)\n"
                      "3. **Avgs**: Avg by city\n\nShall I create these 3 tabs and move the charts onto them?")  # fmt: skip
    calls = [{"name": "propose_add_tab", "args": {"name": n, "chart_ids": [c], "first_tab_name": "Overview"}}
             for n, c in (("Avgs", 50), ("Totals", 41), ("Plain", 42))]  # live: the default named, never said; and
    # the calls in another order than the plan
    res, _ = run_agent(svc, store, alice, 4, [Turn(calls=calls), Turn(text="ok")], "yes please")
    p = res["proposal"]
    assert "Overview" not in p["new"] and p["new"].startswith("New tab: \"No tabs\" -> \"Tabs: Totals (the other charts)")
    svc.approve(alice, p["id"])
    tabs = {t["id"]: t["name"] for t in mb.dashboards[4]["tabs"]}
    assert [t["name"] for t in sorted(mb.dashboards[4]["tabs"], key=lambda t: t["position"])] == ["Totals", "Plain", "Avgs"]
    on = {dc["card_id"]: tabs[dc["dashboard_tab_id"]] for dc in mb.dashboards[4]["dashcards"]}
    assert on == {41: "Totals", 42: "Plain", 50: "Avgs"}



def test_the_apps_own_notes_are_not_what_a_yes_agrees_to(svc, store, mb, alice):
    """Live: "yes please" to 3 suggested tabs -> "the user asked for the SAME charts": the "also" was the app's note
    "You can also try the suggestions just above the message box."."""
    from app.ai.agent import CHIPS_NOTE

    store.add_message(alice, 4, "user", "Suggest how to group these charts into 2 tabs")
    store.add_message(alice, 4, "assistant", "1. **Totals**: Revenue, Revenue (no variable)\n2. **Avgs**: Avg by city\n\n"
                      f"Shall I create these tabs for you?\n\n{CHIPS_NOTE}")  # fmt: skip
    call_ = {"name": "propose_add_tab", "args": {"name": "Avgs", "chart_ids": [50], "first_tab_name": "Totals"}}
    res, model = run_agent(svc, store, alice, 4, [Turn(calls=[call_]), Turn(text="ok")], "yes please")
    assert res["proposal"] and not any(s.get("error") for s in res["steps"])
    assert res["proposal"]["edit"].get("keep") is None



def test_a_yes_to_a_tab_plan_keeps_the_plans_order_whichever_group_the_model_left_in_place(svc, store, mb, alice):
    """Live (282): the model kept the plan's second group where it was (first_tab_name = its name): that tab came first."""
    store.add_message(alice, 4, "user", "Suggest how to group these charts into 3 tabs")
    store.add_message(alice, 4, "assistant", "1. **Totals**: Revenue\n2. **Plain**: Revenue (no variable)\n"
                      "3. **Avgs**: Avg by city\n\nShall I create these 3 tabs and move the charts?")  # fmt: skip
    calls = [{"name": "propose_add_tab", "args": {"name": n, "chart_ids": [c], "first_tab_name": "Plain"}}
             for n, c in (("Totals", 41), ("Avgs", 50))]  # fmt: skip
    res, _ = run_agent(svc, store, alice, 4, [Turn(calls=calls), Turn(text="ok")], "yes please")
    svc.approve(alice, res["proposal"]["id"])
    tabs = sorted(mb.dashboards[4]["tabs"], key=lambda t: t["position"])
    assert [t["name"] for t in tabs] == ["Totals", "Plain", "Avgs"]
    name = {t["id"]: t["name"] for t in tabs}
    assert {dc["card_id"]: name[dc["dashboard_tab_id"]] for dc in mb.dashboards[4]["dashcards"]} == {
        41: "Totals", 42: "Plain", 50: "Avgs"}



@pytest.mark.parametrize("ending", ["Shall I build it? You can also tell me what to change.",
                                    "Shall I create these tabs too?"])  # fmt: skip
def test_a_yes_to_a_tab_plan_moves_unless_it_said_the_same_charts(svc, store, mb, alice, ending):
    """Live: "Here is my plan: 1. Create a Sales tab with: ... Shall I build it? You can also tell me what to change."
    -> "yes please" was refused as "the user asked for the SAME charts"."""
    store.add_message(alice, 4, "user", "Suggest how to group these charts into 2 tabs")
    store.add_message(alice, 4, "assistant", "Here is my plan:\n\n1. Create a **Totals** tab with:\n   - Revenue\n"
                      f"2. Create an **Avgs** tab with:\n   - Avg by city\n\n{ending}")  # fmt: skip
    call_ = {"name": "propose_add_tab", "args": {"name": "Avgs", "chart_ids": [50], "first_tab_name": "Totals"}}
    res, _ = run_agent(svc, store, alice, 4, [Turn(calls=[call_]), Turn(text="ok")], "yes please")
    assert res["proposal"] and not any(s.get("error") for s in res["steps"])
    store.add_message(alice, 4, "assistant", "Shall I show the same charts on a new Avgs tab as well?")
    res, model = run_agent(svc, store, alice, 4, [Turn(calls=[call_]), Turn(text="ok")], "yes")
    assert "SAME charts" in model.results[0][0]["response"]["error"]  # said plainly: still kept on both


# ---------------------------------------------------------------- the "+" button: an empty dashboard, no chat
def test_the_plus_button_makes_an_empty_dashboard_with_empty_tabs(svc, store, mb, alice):
    p = svc.propose_empty_dashboard(alice, 4, "  Sales   review ", ["Overview", "Regions", " "])
    did = p["new_dashboard_id"]
    dash = mb.dashboards[did]
    assert (dash["name"], dash["collection_id"], dash["dashcards"]) == ("Sales review", 5, [])
    assert [t["name"] for t in sorted(dash["tabs"], key=lambda t: t["position"])] == ["Overview", "Regions"]
    assert public(p)["new"] == 'An empty dashboard "Sales review". Tabs: Overview, Regions'
    assert p["request_text"] == "New dashboard: Sales review" and not store.messages(alice, 4, 5)  # no chat
    svc.approve(alice, p["id"])
    assert did in [d["id"] for d in svc.dashboards(alice)]
    svc.undo(alice, p["id"])
    assert did not in mb.dashboards and set(mb.cards) == {41, 42, 50}
    q = svc.propose_empty_dashboard(alice, 4, "Plain", [])
    assert mb.dashboards[q["new_dashboard_id"]].get("tabs") in (None, []) and public(q)["new"] == 'An empty dashboard "Plain"'


@pytest.mark.parametrize("name, tabs, words", [
    ("", [], "Give the new dashboard a name"),
    ("X", ["Only one"], "at least two tab names"),
    ("X", ["A", "a"], "different name"),
    ("X", [f"T{i}" for i in range(11)], "At most 10 tabs"),
])  # fmt: skip
def test_the_plus_button_refusals(svc, mb, alice, name, tabs, words):
    assert words in expect(400, svc.propose_empty_dashboard, alice, 4, name, tabs)
    assert set(mb.dashboards) == {4, 6}


def test_the_plus_button_needs_access_to_the_open_dashboard(svc, mb, alice, bob):
    expect(403, svc.propose_empty_dashboard, bob, 4, "Mine", [])
