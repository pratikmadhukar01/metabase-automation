"""How a chart looks (number format, colour, values, axis titles, goal line) and a table's columns and colour rules.
Preview on a draft copy, approve, undo only what changed; and what is refused."""

import copy

import pytest

from app.integrations import metabase as m
from tests import fakes
from tests.helpers import expect

SUM = '["name","sum"]'


def meta(*cols):
    return [{"name": n, "display_name": label, "base_type": t} for n, label, t in cols]


@pytest.fixture
def mb(monkeypatch):
    city_sum = meta(("city", "City", "type/Text"), ("sum", "Sum of Amount", "type/Float"))
    cards = {
        40: fakes.card(40, "Revenue by city", result_metadata=city_sum,
                       visualization_settings={"graph.dimensions": ["city"], "graph.metrics": ["sum"]}),
        41: fakes.card(41, "Revenue table", "table", result_metadata=meta(
            ("mode", "Payment Mode", "type/Text"), ("sum", "Sum of Amount", "type/Float"),
            ("count", "Count", "type/Integer"))),
        42: fakes.card(42, "Share by city", "pie", result_metadata=city_sum),
        43: fakes.card(43, "Conversion", "scalar", result_metadata=meta(("rate", "Rate", "type/Float"))),
    }  # fmt: skip
    dashboards = {
        4: {"id": 4, "name": "Sales", "parameters": [],
            "dashcards": [fakes.dashcard(i, cid, row=i * 4) for i, cid in enumerate(cards, 1)]},
        6: {"id": 6, "name": "Other", "parameters": [], "dashcards": []},
    }  # fmt: skip
    monkeypatch.setattr(m, "column_max", lambda card_id, column: {"rate": 0.42}.get(column, 23_410_000.0))
    return fakes.use(monkeypatch, fakes.FakeMetabase(cards, dashboards))


def build(svc, user, tool, **args):
    return svc.propose_tool(user, 4, tool, args, "test")


def vs(mb, cid):
    return mb.cards[cid]["visualization_settings"]


# ---------------------------------------------------------------- number format
def test_rupees_in_lakhs_preview_approve_undo(svc, mb, alice):
    before = copy.deepcopy(vs(mb, 40))
    p = build(svc, alice, "propose_chart_format", chart_id=40, number_style="currency", unit="lakhs")
    assert p["kind"] == "format" and "plain number" in p["old"] and "₹, in lakhs, 1 decimal" in p["new"]
    assert vs(mb, 40) == before  # only the preview copy changed
    svc.approve(alice, p["id"])
    fmt = vs(mb, 40)["column_settings"][SUM]
    assert fmt == {"number_style": "currency", "currency": "INR", "currency_style": "symbol", "scale": 0.00001,
                   "suffix": " L", "decimals": 1}  # fmt: skip
    svc.undo(alice, p["id"])
    assert vs(mb, 40) == before


def test_undo_keeps_changes_made_since_to_other_settings(svc, mb, alice):
    p = build(svc, alice, "propose_chart_format", chart_id=40, decimals=0)
    svc.approve(alice, p["id"])
    vs(mb, 40)["graph.show_values"] = True  # someone changed something else in Metabase
    svc.undo(alice, p["id"])
    assert vs(mb, 40) == {"graph.dimensions": ["city"], "graph.metrics": ["sum"], "graph.show_values": True}


def test_undo_refused_when_the_same_setting_changed_since(svc, mb, alice):
    p = build(svc, alice, "propose_chart_format", chart_id=40, decimals=0)
    svc.approve(alice, p["id"])
    vs(mb, 40)["column_settings"][SUM]["decimals"] = 3
    expect(409, svc.undo, alice, p["id"])
    assert vs(mb, 40)["column_settings"][SUM]["decimals"] == 3


def test_approve_is_stale_when_the_setting_changed_after_the_preview(svc, mb, alice):
    p = build(svc, alice, "propose_chart_format", chart_id=40, decimals=0)
    vs(mb, 40)["column_settings"] = {SUM: {"decimals": 2}}
    expect(409, svc.approve, alice, p["id"])
    assert vs(mb, 40)["column_settings"][SUM] == {"decimals": 2}


def test_percent_stored_as_25_gets_a_percent_sign_not_x100(svc, mb, alice, monkeypatch):
    monkeypatch.setattr(m, "column_max", lambda card_id, column: 25.0)
    svc.approve(alice, build(svc, alice, "propose_chart_format", chart_id=40, number_style="percent")["id"])
    assert vs(mb, 40)["column_settings"][SUM] == {"number_style": "decimal", "suffix": "%"}
    p = build(svc, alice, "propose_chart_format", chart_id=40, number_style="number")
    svc.approve(alice, p["id"])
    assert "column_settings" not in vs(mb, 40)  # the % sign goes with the percent


def test_percent_stored_as_a_fraction_uses_metabase_percent(svc, mb, alice):
    svc.approve(alice, build(svc, alice, "propose_chart_format", chart_id=43, number_style="percent")["id"])
    assert vs(mb, 43)["column_settings"]['["name","rate"]'] == {"number_style": "percent"}


def test_small_values_in_crores_get_a_warning(svc, mb, alice, monkeypatch):
    monkeypatch.setattr(m, "column_max", lambda card_id, column: 40_000.0)
    p = build(svc, alice, "propose_chart_format", chart_id=40, unit="crores")
    assert p["warnings"] and "about 0" in p["warnings"][0]


# ---------------------------------------------------------------- colour, values, axes, goal
def test_colour_values_and_axis_titles_in_one_change(svc, mb, alice):
    p = build(svc, alice, "propose_chart_format", chart_id=40, color="green", show_values=True,
              x_axis_title="City", y_axis_title="")  # fmt: skip
    svc.approve(alice, p["id"])
    s = vs(mb, 40)
    assert s["series_settings"]["sum"]["color"] == "#88BF4D" and s["graph.show_values"] is True
    assert s["graph.x_axis.title_text"] == "City" and s["graph.y_axis.labels_enabled"] is False
    svc.undo(alice, p["id"])
    assert vs(mb, 40) == {"graph.dimensions": ["city"], "graph.metrics": ["sum"]}


def test_goal_line_is_saved_in_the_shown_unit(svc, mb, alice):
    svc.approve(alice, build(svc, alice, "propose_chart_format", chart_id=40, unit="lakhs")["id"])
    p = build(svc, alice, "propose_chart_format", chart_id=40, goal_value="2,00,00,000", goal_label="Target")
    assert "at 20,000,000 (Target)" in p["new"]
    svc.approve(alice, p["id"])
    assert vs(mb, 40)["graph.goal_value"] == 200 and vs(mb, 40)["graph.show_goal"] is True


def test_changing_the_unit_keeps_the_goal_at_the_same_amount(svc, mb, alice):
    vs(mb, 40).update({"graph.show_goal": True, "graph.goal_value": 20_000_000, "graph.goal_label": "Target"})
    svc.approve(alice, build(svc, alice, "propose_chart_format", chart_id=40, unit="crores")["id"])
    assert vs(mb, 40)["graph.goal_value"] == 2


def test_remove_goal(svc, mb, alice):
    vs(mb, 40).update({"graph.show_goal": True, "graph.goal_value": 5})
    svc.approve(alice, build(svc, alice, "propose_chart_format", chart_id=40, remove_goal=True)["id"])
    assert vs(mb, 40)["graph.show_goal"] is False


def test_format_refusals(svc, mb, alice):
    assert "pie" in expect(400, build, svc, alice, "propose_chart_format", chart_id=42, color="red")
    assert "no axes" in expect(400, build, svc, alice, "propose_chart_format", chart_id=43, x_axis_title="x")
    assert "goal" in expect(400, build, svc, alice, "propose_chart_format", chart_id=42, goal_value=5).lower()
    assert "Which column" in expect(400, build, svc, alice, "propose_chart_format", chart_id=41, decimals=0)
    assert "no column" in expect(400, build, svc, alice, "propose_chart_format", chart_id=40, column="x", decimals=0)
    assert "unit" in expect(400, build, svc, alice, "propose_chart_format", chart_id=40, unit="dozens")
    assert "already looks" in expect(400, build, svc, alice, "propose_chart_format", chart_id=40, show_values=False)
    assert "already looks" in expect(400, build, svc, alice, "propose_chart_format", chart_id=40, remove_goal=True)
    assert "Say what" in expect(400, build, svc, alice, "propose_chart_format", chart_id=40)
    expect(400, build, svc, alice, "propose_chart_format", chart_id=60, decimals=0)  # Bob's chart
    assert not mb.writes


# ---------------------------------------------------------------- table columns and colour rules
def test_hide_rename_and_reorder_table_columns(svc, mb, alice):
    p = build(svc, alice, "propose_table_columns", chart_id=41, hide=["Count"], order=["Sum of Amount", "mode"],
              rename=[{"column": "sum", "new_name": "Revenue"}])  # fmt: skip
    assert "Payment Mode, Sum of Amount, Count" in p["old"] and "Sum of Amount, Payment Mode" in p["new"]
    svc.approve(alice, p["id"])
    s = vs(mb, 41)
    assert s["table.columns"] == [{"name": "sum", "enabled": True}, {"name": "mode", "enabled": True},
                                  {"name": "count", "enabled": False}]  # fmt: skip
    assert s["column_settings"][SUM]["column_title"] == "Revenue"
    svc.undo(alice, p["id"])
    assert vs(mb, 41) == {}


def test_table_column_refusals(svc, mb, alice):
    assert "table charts" in expect(400, build, svc, alice, "propose_table_columns", chart_id=40, hide=["sum"])
    assert "no column" in expect(400, build, svc, alice, "propose_table_columns", chart_id=41, hide=["profit"])
    assert "at least one" in expect(
        400, build, svc, alice, "propose_table_columns", chart_id=41, hide=["mode", "sum", "count"]
    )
    assert "Nothing to change" in expect(400, build, svc, alice, "propose_table_columns", chart_id=41)


def test_red_rows_below_target_then_remove_rules(svc, mb, alice):
    p = build(svc, alice, "propose_highlight", chart_id=41, column="Sum of Amount", operator="below",
              value="20,00,000", color="red", whole_row=True)  # fmt: skip
    assert "rows red when Sum of Amount < 2000000" in p["new"]
    svc.approve(alice, p["id"])
    rule = vs(mb, 41)["table.column_formatting"][0]
    assert {k: rule[k] for k in ("columns", "type", "operator", "value", "color", "highlight_row")} == {
        "columns": ["sum"], "type": "single", "operator": "<", "value": 2000000, "color": "#ED6E6E",
        "highlight_row": True}  # fmt: skip
    gone = build(svc, alice, "propose_highlight", chart_id=41, column="sum", remove=True)
    svc.approve(alice, gone["id"])
    assert vs(mb, 41)["table.column_formatting"] == []
    svc.undo(alice, gone["id"])
    assert len(vs(mb, 41)["table.column_formatting"]) == 1


def test_highlight_refusals(svc, mb, alice):
    assert "tables and number tiles" in expect(
        400, build, svc, alice, "propose_highlight", chart_id=40, column="sum", operator="<", value=5, color="red"
    )
    assert "Which colour" in expect(
        400, build, svc, alice, "propose_highlight", chart_id=41, column="sum", operator="<", value=5
    )  # never a colour the user did not give
    assert "Which column" in expect(400, build, svc, alice, "propose_highlight", chart_id=41, operator="<", value=5)
    assert "no colour rules" in expect(400, build, svc, alice, "propose_highlight", chart_id=41, column="sum",
                                       remove=True)  # fmt: skip


# ---------------------------------------------------------------- what Gemini is told
def test_the_dashboard_view_shows_each_charts_look(mb):
    from app.ai.tools.format import look_words

    card = mb.cards[40]
    card["visualization_settings"].update({"graph.show_values": True, "column_settings": {
        SUM: {"number_style": "currency", "scale": 0.00001, "suffix": " L"}}})  # fmt: skip
    assert look_words(card) == "sum: ₹, in lakhs; values shown"
    assert look_words(mb.cards[41]) == ""


def test_renaming_a_column_never_renames_the_chart(svc, mb, alice):
    from app.ai import tools

    ctx = svc.context(alice, [4])
    ctx.said = "rename the Sum column to Revenue"
    assert "propose_table_columns" in tools.wrong_kind(ctx, 4, {"chart_id": 41, "field": "name"})
    ctx.said = "rename the Revenue table chart to Revenue by mode"
    assert tools.wrong_kind(ctx, 4, {"chart_id": 41, "field": "name"}) is None


# ---------------------------------------------------------------- colours on every kind of chart
@pytest.fixture
def split(mb, monkeypatch):
    """Chart 44: bars by city, split by payment mode. Chart 42 (pie) slices are payment modes."""
    mb.cards[44] = fakes.card(44, "Revenue by city and mode", result_metadata=meta(
        ("city", "City", "type/Text"), ("mode", "Payment Mode", "type/Text"), ("sum", "Sum of Amount", "type/Float")),
        visualization_settings={"graph.dimensions": ["city", "mode"], "graph.metrics": ["sum"]})  # fmt: skip
    mb.dashboards[4]["dashcards"].append(fakes.dashcard(9, 44, row=40))
    monkeypatch.setattr(m, "column_values", lambda card_id, column: ["UPI", "Card", "COD"])
    return mb


def test_a_colour_per_series_of_a_split_chart(svc, split, alice):
    p = build(svc, alice, "propose_chart_format", chart_id=44,
              colors=[{"name": "upi", "color": "blue"}, {"name": "Card", "color": "#00AA00"}])  # fmt: skip
    assert "UPI colour: blue" in p["new"] and "Card colour: #00AA00" in p["new"]
    svc.approve(alice, p["id"])
    assert vs(split, 44)["series_settings"] == {"UPI": {"color": "#509EE3"}, "Card": {"color": "#00AA00"}}
    svc.undo(alice, p["id"])
    assert "series_settings" not in vs(split, 44)


def test_one_colour_for_a_split_chart_warns_the_series_look_alike(svc, split, alice):
    p = build(svc, alice, "propose_chart_format", chart_id=44, color="red")
    assert "cannot be told apart" in p["warnings"][0]
    svc.approve(alice, p["id"])
    assert {k: v["color"] for k, v in vs(split, 44)["series_settings"].items()} == dict.fromkeys(
        ["UPI", "Card", "COD"], "#EF8C8C"
    )


def test_pie_slice_colours_also_update_saved_rows(svc, split, alice):
    vs(split, 42)["pie.rows"] = [{"key": "UPI", "name": "UPI", "color": "#111111", "defaultColor": True},
                                 {"key": "Card", "name": "Card", "color": "#222222", "defaultColor": True}]  # fmt: skip
    p = build(svc, alice, "propose_chart_format", chart_id=42, colors=[{"name": "UPI", "color": "purple"}])
    svc.approve(alice, p["id"])
    s = vs(split, 42)
    assert s["pie.colors"] == {"UPI": "#A989C5"}
    assert s["pie.rows"][0] == {"key": "UPI", "name": "UPI", "color": "#A989C5", "defaultColor": False}
    assert s["pie.rows"][1]["defaultColor"] is True  # other slices untouched
    svc.undo(alice, p["id"])
    assert "pie.colors" not in vs(split, 42) and vs(split, 42)["pie.rows"][0]["color"] == "#111111"


def test_colour_refusals_say_what_is_possible(svc, split, alice):
    assert "each slice" in expect(400, build, svc, alice, "propose_chart_format", chart_id=42, color="red")
    assert "Its slices: UPI, Card, COD" in expect(
        400, build, svc, alice, "propose_chart_format", chart_id=42, colors=[{"name": "Cash", "color": "red"}]
    )
    assert "Its series: UPI, Card, COD" in expect(
        400, build, svc, alice, "propose_chart_format", chart_id=44, colors=[{"name": "Cash", "color": "red"}]
    )
    assert "propose_highlight" in expect(400, build, svc, alice, "propose_chart_format", chart_id=41, color="red")
    assert "Unknown colour" in expect(400, build, svc, alice, "propose_chart_format", chart_id=40, color="sky")
    assert not split.writes


def test_waterfall_and_progress_colours(svc, split, alice):
    split.cards[44]["display"] = "waterfall"
    assert "increase, decrease and total" in expect(
        400, build, svc, alice, "propose_chart_format", chart_id=44, color="red"
    )
    p = build(svc, alice, "propose_chart_format", chart_id=44,
              colors=[{"name": "down", "color": "red"}, {"name": "total", "color": "black"}])  # fmt: skip
    svc.approve(alice, p["id"])
    assert (
        vs(split, 44)["waterfall.decrease_color"] == "#EF8C8C" and vs(split, 44)["waterfall.total_color"] == "#4C5773"
    )
    split.cards[43]["display"] = "progress"
    svc.approve(alice, build(svc, alice, "propose_chart_format", chart_id=43, color="green")["id"])
    assert vs(split, 43)["progress.color"] == "#88BF4D"


def test_number_tile_colour_by_value_then_remove(svc, mb, alice):
    p = build(svc, alice, "propose_highlight", chart_id=43, operator="below", value="1,00,000", color="red")
    assert "red when < 100,000" in p["new"]
    svc.approve(alice, p["id"])
    svc.approve(alice, build(svc, alice, "propose_highlight", chart_id=43, operator=">=", value=100000,
                             color="green")["id"])  # fmt: skip
    assert [(x["min"], x["max"], x["color"]) for x in vs(mb, 43)["scalar.segments"]] == [
        (None, 100000, "#ED6E6E"), (100000, None, "#84BB4C")]  # fmt: skip
    assert "below or above" in expect(400, build, svc, alice, "propose_highlight", chart_id=43, operator="=", value=1,
                                      color="red")  # fmt: skip
    gone = build(svc, alice, "propose_highlight", chart_id=43, remove=True)
    svc.approve(alice, gone["id"])
    assert vs(mb, 43)["scalar.segments"] == []


def test_one_colour_for_a_number_tile(svc, mb, alice):
    svc.approve(alice, build(svc, alice, "propose_chart_format", chart_id=43, color="blue")["id"])
    assert vs(mb, 43)["scalar.segments"] == [{"min": None, "max": None, "color": "#509EE3", "label": ""}]


def test_colours_come_from_the_user_never_from_gemini(svc, split, alice):
    from app.ai import tools

    ctx = svc.context(alice, [4])
    ctx.said = "can you help me change the colours of charts?"  # no colour named: ask first
    out = tools.run_tool(ctx, "propose_chart_format", {"chart_id": 44, "color": "blue"})
    assert "ask which charts and which colours" in out["error"]
    rule = {"chart_id": 41, "column": "sum", "operator": "<", "value": 5, "color": "red"}
    out = tools.run_tool(ctx, "propose_highlight", rule)
    assert "ask" in out["error"]
    ctx.said, ctx.last_ask = "yes all of them", "change all charts colours to red"  # said just before
    assert "proposal_id" in tools.run_tool(ctx, "propose_chart_format", {"chart_id": 44, "color": "#EF8C8C"})
    ctx = svc.context(alice, [4])
    ctx.said = "make UPI blue and Card green in the city chart"
    assert "proposal_id" in tools.run_tool(ctx, "propose_chart_format", {
        "chart_id": 44, "colors": [{"name": "UPI", "color": "blue"}, {"name": "Card", "color": "green"}]})  # fmt: skip


# ---------------------------------------------------------------- colours the user agreed to or copied
def test_yes_to_the_colour_the_assistant_offered(svc, split, alice):
    from app.ai import tools

    ctx = svc.context(alice, [4])
    ctx.said, ctx.last_ask = "yes add it", "same as first two"
    ctx.last_reply = 'Shall I set the colour of "Revenue by city and mode" to red as well?'
    assert "proposal_id" in tools.run_tool(ctx, "propose_chart_format", {"chart_id": 44, "color": "red"})
    ctx.said = "hmm, not sure"  # no agreement: the offered colour is not the user's
    assert "error" in tools.run_tool(ctx, "propose_chart_format", {"chart_id": 44, "color": "red"})


def test_same_colour_as_another_chart_is_copied_exactly(svc, split, alice):
    from app.ai import tools

    split.cards[40]["visualization_settings"]["series_settings"] = {"sum": {"color": "#EF8C8C"}}
    split.cards[42]["visualization_settings"] = {"pie.colors": {"Mumbai": "#7172AD"}}
    ctx = svc.context(alice, [4])
    ctx.said = "make the split chart the same colour as Revenue by city"
    assert "proposal_id" in tools.run_tool(ctx, "propose_chart_format", {"chart_id": 44, "color": "#EF8C8C"})
    assert "proposal_id" in tools.run_tool(ctx, "propose_chart_format", {"chart_id": 44, "color": "red"})  # same hex
    out = tools.run_tool(ctx, "propose_chart_format", {"chart_id": 44, "color": "blue"})  # not on any chart
    assert "same colour as another chart" in out["error"] and "#7172AD" in out["error"] and "red" in out["error"]


def test_same_colour_when_no_chart_has_one_asks(svc, split, alice):
    from app.ai import tools

    ctx = svc.context(alice, [4])
    ctx.said = "same colour as the pie please"
    out = tools.run_tool(ctx, "propose_chart_format", {"chart_id": 44, "color": "blue"})
    assert "none of its charts has a colour set, so ask" in out["error"]


def test_every_kind_of_colour_is_shown_to_gemini():
    from app.ai.tools.format import look_words

    card = {"visualization_settings": {"pie.colors": {"UPI": "#509EE3"}, "waterfall.total_color": "#88BF4D",
                                       "scalar.segments": [{"min": None, "max": 5, "color": "#EF8C8C"}]}}  # fmt: skip
    words = look_words(card)
    assert "UPI slice colour blue" in words and "total colour green" in words and "range colour red" in words


# ---------------------------------------------------------------- colours Metabase saved by name, visualizer tiles
TILE = {"visualization": {  # the same chart placed again, set up in Metabase's visualizer (seen on a real dashboard)
    "display": "combo",
    "columnValuesMapping": {"COLUMN_1": [{"sourceId": "card:40", "originalName": "city", "name": "COLUMN_1"}],
                            "COLUMN_2": [{"sourceId": "card:40", "originalName": "sum", "name": "COLUMN_2"}]},
    "settings": {"series_settings": {"COLUMN_2": {"color": "#EF8C8C", "color_name": "accent3"}},
                 "graph.dimensions": ["COLUMN_1"], "graph.metrics": ["COLUMN_2"]}}}  # fmt: skip


def test_a_colour_saved_by_name_in_metabase_is_replaced_not_left_to_win(svc, mb, alice):
    vs(mb, 40)["series_settings"] = {"sum": {"color": "#EF8C8C", "color_name": "accent3"}}
    p = build(svc, alice, "propose_chart_format", chart_id=40, color="green")
    assert "colour: red" in p["old"] and "colour: green" in p["new"]
    svc.approve(alice, p["id"])
    assert vs(mb, 40)["series_settings"] == {"sum": {"color": "#88BF4D"}}  # the name is gone: green is drawn
    svc.undo(alice, p["id"])
    assert vs(mb, 40)["series_settings"] == {"sum": {"color": "#EF8C8C", "color_name": "accent3"}}


def test_the_right_colour_under_a_different_name_is_still_fixed(svc, mb, alice):
    vs(mb, 40)["series_settings"] = {"sum": {"color": "#88BF4D", "color_name": "accent3"}}  # green, drawn red
    p = build(svc, alice, "propose_chart_format", chart_id=40, color="green")
    assert "colour: red" in p["old"]
    svc.approve(alice, p["id"])
    assert vs(mb, 40)["series_settings"] == {"sum": {"color": "#88BF4D"}}


def test_a_visualizer_tile_of_the_chart_gets_the_colour_too(svc, mb, alice):
    import copy

    mb.dashboards[4]["dashcards"].append(fakes.dashcard(9, 40, row=40, viz=copy.deepcopy(TILE)))
    p = build(svc, alice, "propose_chart_format", chart_id=40, color="green")
    assert len(p["tiles"]) == 1 and "also on 1 more tile" in p["new"]
    svc.approve(alice, p["id"])
    tile = next(dc for dc in mb.dashboards[4]["dashcards"] if dc["id"] == 9)["visualization_settings"]
    assert tile["visualization"]["settings"]["series_settings"] == {"COLUMN_2": {"color": "#88BF4D"}}
    assert vs(mb, 40)["series_settings"] == {"sum": {"color": "#88BF4D"}}
    svc.undo(alice, p["id"])
    tile = next(dc for dc in mb.dashboards[4]["dashcards"] if dc["id"] == 9)["visualization_settings"]
    assert tile == TILE and "series_settings" not in vs(mb, 40)


def test_a_tile_changed_after_the_preview_makes_approve_stale(svc, mb, alice):
    import copy

    mb.dashboards[4]["dashcards"].append(fakes.dashcard(9, 40, row=40, viz=copy.deepcopy(TILE)))
    p = build(svc, alice, "propose_chart_format", chart_id=40, color="green")
    tile = next(dc for dc in mb.dashboards[4]["dashcards"] if dc["id"] == 9)["visualization_settings"]
    tile["visualization"]["settings"]["series_settings"]["COLUMN_2"]["color"] = "#000000"  # edited in Metabase
    assert "changed by someone else" in expect(409, svc.approve, alice, p["id"])


def test_only_the_tile_needs_it_when_the_chart_is_already_green(svc, mb, alice):
    import copy

    vs(mb, 40)["series_settings"] = {"sum": {"color": "#88BF4D"}}
    mb.dashboards[4]["dashcards"].append(fakes.dashcard(9, 40, row=40, viz=copy.deepcopy(TILE)))
    p = build(svc, alice, "propose_chart_format", chart_id=40, color="green")  # not "already looks like that"
    assert p["tiles"]


def test_gemini_sees_the_colour_a_tile_draws(svc, mb, alice):
    import copy

    from app.ai.tools.format import as_drawn, look_words

    dc = fakes.dashcard(9, 40, viz=copy.deepcopy(TILE))
    dc["card"] = mb.cards[40]
    assert look_words(as_drawn(dc)) == "sum colour red"


# ---------------------------------------------------------------- a chart saved as a table, drawn as bars by its tile
DRAWN_AS_BARS = {"visualization": {  # as on a real dashboard: the chart is a table, the tile draws bars
    "display": "bar",
    "columnValuesMapping": {"COLUMN_1": [{"sourceId": "card:41", "originalName": "mode", "name": "COLUMN_1"}],
                            "COLUMN_2": [{"sourceId": "card:41", "originalName": "sum", "name": "COLUMN_2"}]},
    "settings": {"graph.dimensions": ["COLUMN_1"], "graph.metrics": ["COLUMN_2"]}}}  # fmt: skip


@pytest.fixture
def bars(mb):
    dc = next(d for d in mb.dashboards[4]["dashcards"] if d["card_id"] == 41)
    dc["visualization_settings"] = copy.deepcopy(DRAWN_AS_BARS)
    return lambda: next(d for d in mb.dashboards[4]["dashcards"] if d["card_id"] == 41)  # as saved now


def test_axis_titles_work_on_a_table_the_dashboard_draws_as_bars(svc, mb, alice, bars):
    p = build(svc, alice, "propose_chart_format", chart_id=41, x_axis_title="PAYMENT MODE")
    assert 'X axis title: "PAYMENT MODE" (on the dashboard tile that draws this chart)' in p["new"]
    assert len(p["tiles"]) == 1
    svc.approve(alice, p["id"])
    tile = bars()["visualization_settings"]["visualization"]
    assert tile["settings"]["graph.x_axis.title_text"] == "PAYMENT MODE" and tile["display"] == "bar"
    svc.undo(alice, p["id"])
    assert bars()["visualization_settings"] == DRAWN_AS_BARS


def test_the_assistant_is_told_the_type_the_dashboard_draws(svc, mb, alice, bars):
    from app.ai import contexts
    from app.ai.tools import run_tool

    ctx = svc.context(alice, [4])
    s = contexts.build("v2", svc, alice, 4, ctx).system
    assert "41 | Revenue table | bar (drawn so by its tile; saved as table) |" in s
    v1 = contexts.build("v1", svc, alice, 4, svc.context(alice, [4])).system
    assert '"Revenue table" (bar)' in v1
    assert run_tool(ctx, "get_chart", {"chart_id": 41})["display"] == "bar"


def test_a_type_change_changes_the_tile_that_draws_it(svc, mb, alice, bars):
    p = build(svc, alice, "propose_change", chart_id=41, field="display", new_value="line")
    assert p["kind"] == "format" and p["new"] == "chart type on the dashboard: line"
    svc.approve(alice, p["id"])
    assert bars()["visualization_settings"]["visualization"]["display"] == "line"
    assert mb.cards[41]["display"] == "table"  # the saved chart is left as it is: the tile decides what is shown
    svc.undo(alice, p["id"])
    assert bars()["visualization_settings"] == DRAWN_AS_BARS
    assert "already draws this chart as a bar" in expect(
        400, build, svc, alice, "propose_change", chart_id=41, field="display", new_value="bar"
    )


def test_table_only_settings_are_refused_when_the_dashboard_draws_bars(svc, mb, alice, bars):
    assert "draws this one as a bar" in expect(
        400, build, svc, alice, "propose_table_columns", chart_id=41, hide=["count"]
    )


# ---------------------------------------------------------------- axis title case, worked out in code
def test_uppercase_axis_titles_use_the_titles_metabase_shows_by_default(svc, mb, alice):
    """Reported: "x and y axis of all charts to uppercase" wrote "X AXIS" / "Y AXIS" on charts with default titles."""
    p = build(svc, alice, "propose_chart_format", chart_id=40, x_axis_case="upper", y_axis_case="upper")
    assert 'X axis title: default ("City")' in p["old"] and 'Y axis title: default ("Sum of Amount")' in p["old"]
    assert 'X axis title: "CITY"; Y axis title: "SUM OF AMOUNT"' in p["new"]
    svc.approve(alice, p["id"])
    s = mb.cards[40]["visualization_settings"]
    assert s["graph.x_axis.title_text"] == "CITY" and s["graph.y_axis.title_text"] == "SUM OF AMOUNT"


def test_a_title_already_set_keeps_its_words_and_changes_case(svc, mb, alice):
    mb.cards[40]["visualization_settings"]["graph.x_axis.title_text"] = "Town name"
    p = build(svc, alice, "propose_chart_format", chart_id=40, x_axis_case="title")
    assert "X axis title: Town name" in p["old"] and '"Town Name"' in p["new"]


def test_case_on_a_table_drawn_as_bars_uses_the_tiles_columns(svc, mb, alice, bars):
    p = build(svc, alice, "propose_chart_format", chart_id=41, x_axis_case="upper", y_axis_case="upper")
    assert '"PAYMENT MODE"' in p["new"] and '"SUM OF AMOUNT"' in p["new"]


@pytest.mark.parametrize("title", ["X AXIS", "y axis", "x-axis title", "default", "Title"])
def test_a_placeholder_is_never_written_as_a_title(svc, mb, alice, title):
    err = expect(400, build, svc, alice, "propose_chart_format", chart_id=40, x_axis_title=title)
    assert "is not a title" in err and '"City"' in err and "x_axis_case" in err
    assert not mb.writes


def test_case_needs_an_axis_and_a_known_case(svc, mb, alice):
    assert "no axes" in expect(400, build, svc, alice, "propose_chart_format", chart_id=42, x_axis_case="upper")
    assert "must be one of" in expect(400, build, svc, alice, "propose_chart_format", chart_id=40, x_axis_case="shout")


def test_get_chart_says_what_the_axes_show(svc, mb, alice):
    from app.ai.tools import run_tool

    out = run_tool(svc.context(alice, [4]), "get_chart", {"chart_id": 40})
    assert out["axis_titles"] == {"x": "City", "y": "Sum of Amount"}


# ---------------------------------------------------------------- the reported pie chat
def _pie_statuses(split, monkeypatch):
    monkeypatch.setattr(m, "column_values", lambda card_id, column: ["delivered", "shipped", "canceled"])


def test_the_users_pie_colours_are_used_white_black_and_a_misspelt_slice(svc, split, alice, monkeypatch):
    """Reported: "delivered: green, shipped: white, cancelled: black or any other" -> nothing prepared, then a reply
    saying a preview was ready. White was not a known colour and "cancelled" did not match the slice "canceled"."""
    from app.ai import tools

    _pie_statuses(split, monkeypatch)
    ctx = svc.context(alice, [4])
    ctx.said = "delivered : green, shipped : white, cancelled : black or any other"
    out = tools.run_tool(ctx, "propose_chart_format", {"chart_id": 42, "colors": [
        {"name": "delivered", "color": "green"}, {"name": "shipped", "color": "white"},
        {"name": "cancelled", "color": "black"}]})  # fmt: skip
    p = ctx.proposals[out["proposal_id"]]
    assert "shipped slice colour: default" in p["old"] and "shipped slice colour: white" in p["new"]
    assert "canceled slice colour: black" in p["new"]


def test_a_colour_swapped_in_is_refused_naming_it_and_the_users_colours(svc, split, alice, monkeypatch):
    from app.ai import tools

    _pie_statuses(split, monkeypatch)
    ctx = svc.context(alice, [4])
    ctx.said = "delivered : green, shipped : white, cancelled : black"
    out = tools.run_tool(ctx, "propose_chart_format", {"chart_id": 42, "colors": [
        {"name": "delivered", "color": "green"}, {"name": "shipped", "color": "yellow"},
        {"name": "canceled", "color": "red"}]})  # fmt: skip
    assert 'did not say "yellow", "red"' in out["error"] and "green, white, black" in out["error"]


def test_any_other_colour_leaves_the_choice_to_the_assistant(svc, split, alice, monkeypatch):
    from app.ai import tools

    _pie_statuses(split, monkeypatch)
    ctx = svc.context(alice, [4])
    ctx.said = "delivered green, the rest any other colour"
    out = tools.run_tool(ctx, "propose_chart_format", {"chart_id": 42, "colors": [
        {"name": "delivered", "color": "green"}, {"name": "shipped", "color": "blue"}]})  # fmt: skip
    assert "proposal_id" in out


@pytest.mark.parametrize("name, hexcode", [("white", "#FFFFFF"), ("navy", "#000080"), ("light blue", "#ADD8E6"),
                                           ("green", "#88BF4D")])  # fmt: skip
def test_any_css_colour_name_works_and_palette_names_keep_metabases_shade(svc, split, alice, name, hexcode):
    p = build(svc, alice, "propose_chart_format", chart_id=40, color=name)
    svc.approve(alice, p["id"])
    assert vs(split, 40)["series_settings"]["sum"]["color"] == hexcode


def test_a_slice_spelt_close_to_two_is_not_guessed(svc, split, alice, monkeypatch):
    monkeypatch.setattr(m, "column_values", lambda card_id, column: ["canceled", "cancelad"])
    err = expect(
        400, build, svc, alice, "propose_chart_format", chart_id=42, colors=[{"name": "cancelled", "color": "red"}]
    )
    assert "no slice 'cancelled'" in err and "canceled, cancelad" in err


def test_counts_are_never_made_a_share_of_the_total_by_a_percent_sign(svc, mb, alice):
    """BUG-27: "show the order counts as percentages of total" gave a % suffix, so 96,478 read "96,478%"."""
    expect(400, build, svc, alice, "propose_chart_format", chart_id=40, number_style="percent")  # 23,410,000 max


def test_number_tile_prefix_and_suffix(svc, mb, alice):
    """BUG-34: "cannot add a suffix" on a number tile."""
    p = build(svc, alice, "propose_chart_format", chart_id=40, suffix=" orders", prefix="Total: ")
    svc.approve(alice, p["id"])
    assert vs(mb, 40)["column_settings"][SUM] == {"suffix": " orders", "prefix": "Total: "}


def test_two_colour_rules_in_one_message_are_both_kept(svc, mb, alice):
    """BUG-36: "red when below 1.5 lakh and green when above 2 lakh" kept only the green rule."""
    calls = [{"tool": "propose_highlight", "chart_id": 43, "operator": "below", "value": 150000, "color": "red"},
             {"tool": "propose_highlight", "chart_id": 43, "operator": "above", "value": 200000, "color": "green"}]  # fmt: skip
    p = svc.propose_many(alice, 4, calls)
    assert "red when < 150,000" in p["new"] and "green when > 200,000" in p["new"]
    svc.approve(alice, p["id"])
    assert [(x["min"], x["max"], x["color"]) for x in vs(mb, 43)["scalar.segments"]] == [
        (None, 150000, "#ED6E6E"), (200000, None, "#84BB4C")]  # fmt: skip


def test_undo_only_the_colour_puts_the_default_colour_back(svc, mb, alice):
    """BUG-48 live: "undo just the colour change" was refused: the earlier colour was none, and "none" or "default"
    was not a colour the user said."""
    from app.ai import tools

    svc.approve(alice, build(svc, alice, "propose_chart_format", chart_id=40, color="orange")["id"])
    ctx = svc.context(alice, [4])
    ctx.said = "make it purple"  # the default colour only when the user asks to undo, reset or remove one
    assert (
        "default colour" in tools.run_tool(ctx, "propose_chart_format", {"chart_id": 40, "color": "default"})["error"]
    )
    ctx.said = "undo just the colour change from my last change"
    out = tools.run_tool(ctx, "propose_chart_format", {"chart_id": 40, "color": "default"})
    ops = ctx.proposals[out["proposal_id"]]["ops"]
    assert [(o["path"], o["set"]) for o in ops] == [(["series_settings", "sum", "color"], False)]
    p = svc.propose_tool(alice, 4, "propose_chart_format", {"chart_id": 40, "color": "default"}, "undo the colour")
    assert "default" in p["new"]
    svc.approve(alice, p["id"])
    assert "color" not in (vs(mb, 40).get("series_settings") or {}).get("sum", {})


def test_a_colour_for_a_slice_grouped_into_other_is_flagged(svc, split, alice, monkeypatch):
    """BUG-33: colours for "shipped" and "canceled" were accepted, but the pie shows them only inside "Other"."""
    asked = []
    monkeypatch.setattr(m, "small_slices", lambda cid, label, metric, pct: asked.append(pct) or {"COD"})
    p = build(svc, alice, "propose_chart_format", chart_id=42,
              colors=[{"name": "COD", "color": "red"}, {"name": "UPI", "color": "blue"}])  # fmt: skip
    assert asked == [2.5]  # Metabase's own limit when the chart sets none
    said = " ".join(p.get("warnings") or [])
    assert '"COD" is under 2.5% of the total' in said and '"UPI"' not in said


def test_small_slices_are_found_from_the_chart_result(mb, monkeypatch):
    rows = [["UPI", 900], ["Card", 80], ["COD", 20], ["COD", 1]]
    monkeypatch.setattr(m, "mb", lambda *a, **k: {"data": {"cols": [{"name": "mode"}, {"name": "n"}], "rows": rows}})
    assert m.small_slices(42, "mode", "n", 2.5) == {"COD"}
    assert m.small_slices(42, "mode", "nope", 2.5) == set()


def test_lakhs_only_when_the_user_asks_or_the_amounts_are_rupees(svc, store, mb, alice):
    # live Q24: "make this dashboard look better" showed Brazilian data "in lakhs"
    from app.ai.agent import Turn
    from tests.helpers import call, run_agent

    lakhs = call("propose_chart_format", chart_id=40, number_style="currency", unit="lakhs")
    res, model = run_agent(svc, store, alice, 4, [lakhs, Turn(text="ok")], "make this dashboard look better")
    assert "Indian units" in model.results[0][0]["response"]["error"] and not res.get("proposal")
    for said in ("show revenue in lakhs", "show it in ₹"):
        res, model = run_agent(svc, store, alice, 4, [lakhs, Turn(text="ok")], said)
        assert res["proposal"] and res["proposal"]["kind"] == "format", said


def test_a_rule_takes_any_colour_the_user_names(svc, mb, alice):
    """Rules took only red, green, yellow, orange and blue: any colour name or #hex works now."""
    p = build(svc, alice, "propose_highlight", chart_id=41, column="sum", operator="<", value=5, color="maroon")
    assert p["kind"] and "maroon" in p["new"].lower() or "#800000" in str(p)
    assert build(svc, alice, "propose_highlight", chart_id=41, column="sum", operator="<", value=5, color="#123456")


def test_a_colour_in_the_users_own_words_is_judged_not_listed():
    """ "bottle green" is no colour name in any list: the AI's hex for it is checked by the judge, never refused."""
    from app.ai.tools import format as fmt
    from app.ai.tools.context import Context

    ctx = Context(1, [4])
    ctx.said = "make the bars bottle green"
    ctx.judge = lambda q: {"theirs": "#006A4E" in q and "bottle green" in q}
    assert fmt._said_colours(ctx, ["#006A4E"]) is None
    ctx.judge = lambda q: {"theirs": False}
    assert fmt._said_colours(ctx, ["#006A4E"])  # the judge says no: refused as before
