"""Changing or removing headings and text boxes already on a dashboard, and a filter's settings (several values or
one, and how it matches). Preview on a draft copy, approve, undo; and what is refused."""

import copy

import pytest

from app.ai import tools
from tests import fakes
from tests.helpers import expect

SQL = "SELECT SUM(amount) FROM orders WHERE 1=1 [[AND city = {{city}}]]"
CITY_TAG = {"city": {"name": "city", "id": "t1", "type": "text", "display-name": "City"}}


def text_box(i, text, style="heading", row=0, height=1):
    return {
        "id": i, "card_id": None, "row": row, "col": 0, "size_x": 24, "size_y": height, "parameter_mappings": [],
        "visualization_settings": {
            "virtual_card": {"name": None, "display": style, "visualization_settings": {}, "dataset_query": {},
                             "archived": False},
            "text": text,
        },
    }  # fmt: skip


def on_column(dc_id, card_id, param="p-city", field=73):
    return fakes.dashcard(
        dc_id,
        card_id,
        row=3,
        mappings=[{"parameter_id": param, "card_id": card_id, "target": ["dimension", ["field", field, None]]}],
    )


@pytest.fixture
def mb(monkeypatch):
    sql = {"type": "native", "database": 2, "native": {"query": SQL, "template-tags": copy.deepcopy(CITY_TAG)}}
    cards = {40: fakes.card(40, "Revenue by city"), 41: fakes.card(41, "Revenue (SQL)", "scalar", dataset_query=sql)}
    dashboards = {
        4: {
            "id": 4,
            "name": "Sales",
            "parameters": [
                {"id": "p-city", "name": "City", "slug": "city", "type": "string/=", "default": ["Pune", "Delhi"]},
                {"id": "p-date", "name": "Date", "slug": "date", "type": "date/all-options", "default": "past30days"},
                {"id": "p-amt", "name": "Amount", "slug": "amt", "type": "number/=", "default": [100]},
            ],
            "dashcards": [
                text_box(101, "Q3 Sales Review"),
                text_box(102, "All amounts are in lakhs", "text", row=1, height=2),
                on_column(1, 40),
                fakes.dashcard(
                    2, 41, row=3, col=12,
                    mappings=[{"parameter_id": "p-city", "card_id": 41, "target": ["variable", ["template-tag", "city"]]}],
                ),  # fmt: skip
            ],
        },
        6: {"id": 6, "name": "Other", "parameters": [], "dashcards": []},
    }
    return fakes.use(monkeypatch, fakes.FakeMetabase(cards, dashboards))


def build(svc, user, tool, **args):
    return svc.propose_tool(user, 4, tool, args, "test")


def box(mb, did, dc_id=None, text=None):
    for dc in mb.dashboards[did]["dashcards"]:
        if dc["card_id"] is None and (dc["id"] == dc_id or dc["visualization_settings"].get("text") == text):
            return dc
    return None


def param(mb, did, pid):
    return next(x for x in mb.dashboards[did]["parameters"] if x["id"] == pid)


# ---------------------------------------------------------------- headings and text boxes
def test_new_words_for_a_heading_preview_approve_undo(svc, mb, alice):
    before = copy.deepcopy(mb.dashboards[4])
    p = build(svc, alice, "propose_edit_text", text_id=101, new_text="Q4 Sales Review")
    assert p["old"].startswith('Heading "Q3 Sales Review"') and '"Q4 Sales Review"' in p["new"]
    draft = mb.dashboards[p["draft_id"]]
    assert box(mb, p["draft_id"], text="Q4 Sales Review") and box(mb, 4, 101)["visualization_settings"]["text"] == (
        "Q3 Sales Review"
    )  # the preview copy changed, the live dashboard did not
    assert len(draft["dashcards"]) == 4
    svc.approve(alice, p["id"])
    assert box(mb, 4, 101)["visualization_settings"]["text"] == "Q4 Sales Review"
    svc.undo(alice, p["id"])
    assert box(mb, 4, 101)["visualization_settings"] == before["dashcards"][0]["visualization_settings"]


def test_a_heading_becomes_a_text_box(svc, mb, alice):
    p = build(svc, alice, "propose_edit_text", text_id="Q3 Sales", style="text")
    svc.approve(alice, p["id"])
    vs = box(mb, 4, 101)["visualization_settings"]
    assert vs["virtual_card"]["display"] == "text" and vs["text"] == "Q3 Sales Review"


def test_removing_a_text_box_closes_its_gap_and_undo_brings_it_back(svc, mb, alice):
    p = build(svc, alice, "propose_remove_text", text_ids=[102])
    svc.approve(alice, p["id"])
    assert box(mb, 4, text="All amounts are in lakhs") is None
    assert mb.place(4, 40)[0] == 1 and mb.place(4, 41)[0] == 1  # the charts moved up into the free rows
    svc.undo(alice, p["id"])
    back = box(mb, 4, text="All amounts are in lakhs")
    assert back and back["row"] == 1 and mb.place(4, 40)[0] == 3


def test_charts_beside_a_removed_box_stay_where_they_are(svc, mb, alice):
    mb.dashboards[4]["dashcards"][1]["size_x"] = 12  # the note is half width, a chart sits beside it
    mb.dashboards[4]["dashcards"][3].update(row=1)
    p = build(svc, alice, "propose_remove_text", text_ids=[102])
    svc.approve(alice, p["id"])
    assert mb.place(4, 40)[0] == 3 and mb.place(4, 41)[0] == 1


def test_text_box_refusals(svc, mb, alice):
    assert "Which one" in expect(400, build, svc, alice, "propose_edit_text", text_id=999, new_text="x")
    assert "already says" in expect(
        400, build, svc, alice, "propose_edit_text", text_id=101, new_text="Q3 Sales Review"
    )
    assert "empty" in expect(400, build, svc, alice, "propose_edit_text", text_id=101, new_text="  ")
    assert "text_ids" in expect(400, build, svc, alice, "propose_remove_text", text_ids=[])
    expect(400, build, svc, alice, "propose_edit_text", text_id=1, new_text="x")  # a chart's card is not a text box
    assert not mb.writes


def test_a_changed_text_box_makes_the_proposal_stale(svc, mb, alice):
    p = build(svc, alice, "propose_edit_text", text_id=101, new_text="Q4 Sales Review")
    box(mb, 4, 101)["visualization_settings"]["text"] = "Someone else's heading"
    expect(409, svc.approve, alice, p["id"])
    assert box(mb, 4, 101)["visualization_settings"]["text"] == "Someone else's heading"


def test_guards_against_guessing_or_the_wrong_tool(svc, mb, alice):
    ctx = svc.context(alice, [4])
    mb.dashboards[4]["dashcards"].append(text_box(103, "Customers", row=20))
    ctx.said = "change the heading to Overview"  # two headings, none named
    out = tools.run_tool(ctx, "propose_edit_text", {"dashboard_id": 4, "text_id": 101, "new_text": "Overview"})
    assert "ask them" in out["error"]
    ctx = svc.context(alice, [4])
    ctx.said = "change the Q3 heading to Overview"
    assert "proposal_id" in tools.run_tool(
        ctx, "propose_edit_text", {"dashboard_id": 4, "text_id": 101, "new_text": "Overview"}
    )
    ctx.said = "remove the note about lakhs"  # a word only that box has names it
    assert "proposal_id" in tools.run_tool(ctx, "propose_remove_text", {"dashboard_id": 4, "text_ids": [102]})
    ctx.said = "change the heading to say Q4"  # an existing heading: never a new one
    out = tools.run_tool(ctx, "propose_add_text", {"dashboard_id": 4, "text": "Q4"})
    assert "propose_edit_text" in out["error"]
    ctx.said = "add a new heading Q4 at the bottom"
    assert "proposal_id" in tools.run_tool(
        ctx, "propose_add_text", {"dashboard_id": 4, "text": "Q4", "position": "bottom"}
    )
    ctx.said = "rename the heading to Q4"  # never a chart's title
    out = tools.wrong_kind(ctx, 4, {"chart_id": 40, "field": "name"})
    assert "propose_edit_text" in out


def test_the_snapshot_lists_text_boxes_with_their_ids(svc, mb, alice, store):
    from app.ai import contexts

    store.add_message(alice, 4, "user", "hi")
    s = contexts.build("v2", svc, alice, 4, svc.context(alice, [4])).system
    assert "101 | heading | Q3 Sales Review" in s and "102 | text | All amounts are in lakhs" in s


# ---------------------------------------------------------------- filter settings
def test_one_value_only_keeps_the_first_default_and_undo_restores(svc, mb, alice):
    before = copy.deepcopy(mb.dashboards[4]["parameters"])
    mb.dashboards[4]["dashcards"][3]["parameter_mappings"] = []  # City feeds only the column chart
    p = build(svc, alice, "propose_filter_settings", filter_name="City", multi_select=False)
    assert "several values" in p["old"] and "one value" in p["new"] and "does not fit" in p["new"]
    svc.approve(alice, p["id"])
    city = param(mb, 4, "p-city")
    assert city["isMultiSelect"] is False and city["default"] == ["Pune"]
    svc.undo(alice, p["id"])
    assert mb.dashboards[4]["parameters"] == before


def test_contains_on_a_column_filter(svc, mb, alice):
    mb.dashboards[4]["dashcards"][3]["parameter_mappings"] = []
    p = build(svc, alice, "propose_filter_settings", filter_name="City", filter_type="contains")
    svc.approve(alice, p["id"])
    city = param(mb, 4, "p-city")
    assert city["type"] == "string/contains" and "isMultiSelect" not in city and city["default"] == ["Pune"]


@pytest.mark.parametrize(
    "pid,new_type,default",
    [
        ("p-date", "single date", None),  # "past 30 days" is not a single date
        ("p-date", "relative date", "past30days"),
        ("p-amt", "between", None),  # one number is not a range
        ("p-amt", "at least", [100]),
    ],
)
def test_the_default_is_kept_only_when_it_fits(svc, mb, alice, pid, new_type, default):
    name = param(mb, 4, pid)["name"]
    p = build(svc, alice, "propose_filter_settings", filter_name=name, filter_type=new_type)
    svc.approve(alice, p["id"])
    assert param(mb, 4, pid).get("default") == default


def test_filter_settings_refusals(svc, mb, alice):
    def refused(**args):
        return expect(400, build, svc, alice, "propose_filter_settings", **args)

    # City fills the {{city}} variable of a SQL chart: one value, and the SQL decides how it matches
    assert "SQL" in refused(filter_name="City", filter_type="contains")
    mb.dashboards[4]["parameters"][0]["isMultiSelect"] = False
    assert "SQL" in refused(filter_name="City", multi_select=True)
    assert "text filter" in refused(filter_name="City", filter_type="between")  # a number type for a text column
    assert "For a date filter use one of" in refused(filter_name="Date", filter_type="banana")
    assert "takes one value" in refused(filter_name="Date", multi_select=True)
    assert "Nothing to change" in refused(filter_name="Date", filter_type="all options")
    assert "no filter called" in refused(filter_name="Region", multi_select=True)
    assert not mb.writes


def test_the_snapshot_says_what_a_filter_allows(svc, mb, alice, store):
    from app.ai import contexts

    store.add_message(alice, 4, "user", "hi")
    s = contexts.build("v2", svc, alice, 4, svc.context(alice, [4])).system
    assert "City | string/= (is) | one value |" in s  # it fills a SQL variable: one value, whatever the setting says
    assert "Amount | number/= (equal to) | several values |" in s
