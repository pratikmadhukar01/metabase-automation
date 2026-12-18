"""Suggestions when a dashboard opens: tips from our code (free) and business ideas from Gemini (saved, capped)."""

import pytest

from app.ai import ideas
from app.ai.agent import Turn
from app.services.service import ServiceError
from tests import fakes
from tests.helpers import FakeModel
from tests.test_build import mb  # noqa: F401  (fake Sales dashboard 4: SQL charts 41, 42, query-builder 50)

DATE = {"name": "month", "base_type": "type/Date"}
TEXT = {"name": "city", "base_type": "type/Text"}
TEXT2 = {"name": "mode", "base_type": "type/Text"}
NUM = {"name": "total", "base_type": "type/Decimal"}
QB = {"type": "query", "database": 2, "query": {"source-table": 9}}


def chart(cid, display, cols, name=None, filters=()):
    card = fakes.card(cid, name or f"Chart {cid}", display, dataset_query=QB, result_metadata=cols)
    maps = [{"parameter_id": f, "card_id": cid, "target": ["dimension", ["field", 1, None]]} for f in filters]
    return dict(fakes.dashcard(cid, cid, mappings=maps), card=card)


def dash(*dcs, params=(), tabs=None):
    return {
        "id": 9,
        "name": "D",
        "parameters": [{"id": p, "name": p.title(), "slug": p} for p in params],
        "dashcards": list(dcs),
        "tabs": tabs or [],
    }


def keys(found):
    return [t["key"] for t in found]


# ---------------------------------------------------------------- tips (our code, no AI)
def test_chart_type_tips():
    d = dash(
        chart(1, "pie", [DATE, NUM]),
        chart(2, "pie", [TEXT, TEXT2, NUM]),
        chart(3, "bar", [DATE, NUM]),
        chart(4, "scalar", [NUM]),
    )
    assert keys(ideas.tips(d, {})) == ["tip:pie-time:1", "tip:pie-many:2", "tip:bar-time:3"]
    assert ideas.tips(d, {})[0]["prompt"] == 'Change "Chart 1" to a line chart'


def test_filter_tips(monkeypatch):
    from app.integrations import metabase as m

    tables = {"tables": [{"id": 9, "fields": [{"id": 1, "name": "city", "base_type": "type/Text"}]},
                         {"id": 8, "fields": [{"id": 5, "name": "name", "base_type": "type/Text"}]}]}  # fmt: skip
    monkeypatch.setattr(m, "db_metadata", lambda db: tables)
    other = chart(4, "bar", [TEXT, NUM], name="Elsewhere")  # another table: the City filter cannot reach it
    def stage(table):
        return {"lib/type": "mbql/query", "database": 2, "stages": [{"lib/type": "mbql.stage/mbql", "source-table": table}]}

    other["card"]["dataset_query"] = stage(8)
    d = dash(
        chart(1, "bar", [TEXT, NUM], filters=["city"]),
        chart(2, "bar", [TEXT, NUM]),
        chart(3, "scalar", [NUM]),
        other,
        params=["city", "date"],
    )
    for dc in d["dashcards"]:
        dc["card"]["database_id"] = 2
        if dc["card"]["id"] != 4:
            dc["card"]["dataset_query"] = stage(9)
    found = ideas.tips(d, {})
    assert keys(found) == ["tip:filter-unused:date", "tip:charts-unfiltered:City:2,3"]  # BUG-41: not chart 4
    assert found[1]["title"] == 'Let 2 charts follow the "City" filter'
    assert found[1]["prompt"] == 'Connect the "City" filter to "Chart 2" and "Chart 3"'


def test_missing_pieces_tips():
    d = dash(chart(1, "bar", [TEXT, NUM]), chart(2, "table", [TEXT, NUM]))
    found = keys(ideas.tips(d, {"orders": [("created_at", "time"), ("amount", "number")]}))
    assert found == ["tip:headline-numbers", "tip:monthly-trend"]
    assert keys(ideas.tips(d, {"orders": [("amount", "number")]})) == ["tip:headline-numbers"]  # no dates: no trend


def test_empty_dashboard_gets_a_plan_and_a_crowded_one_gets_tabs():
    assert keys(ideas.tips(dash(), {"orders": []})) == ["tip:plan-dashboard"]
    many = dash(*[chart(i, "scalar", [NUM]) for i in range(1, 10)])
    assert keys(ideas.tips(many, {})) == ["tip:split-tabs"]
    assert keys(ideas.tips(dash(*[chart(i, "scalar", [NUM]) for i in range(1, 10)], tabs=[{"id": 1}]), {})) == []


def test_at_most_four_tips():
    d = dash(*[chart(i, "pie", [DATE, NUM]) for i in range(1, 7)])
    assert len(ideas.tips(d, {})) == ideas.MAX_TIPS


# ---------------------------------------------------------------- business ideas (Gemini, never trusted blindly)
def test_ideas_are_cleaned_capped_and_never_repeat_a_chart():
    raw = [
        {
            "title": "Top 10 customers",
            "why": "Who brings the most revenue",
            "prompt": "Add a bar chart of top 10 customers by revenue",
        },
        {"title": "Top 10 customers", "why": "dup", "prompt": "dup"},
        {"title": "Revenue", "why": "already there", "prompt": "x"},
        {"title": "", "why": "no title", "prompt": "x"},
        "not an idea",
        {"title": "Repeat customers", "why": "x" * 500, "prompt": "Add a pie of repeat vs new customers"},
        {"title": "A", "why": "w", "prompt": "p"},
        {"title": "B", "why": "w", "prompt": "p"},
        {"title": "C", "why": "w", "prompt": "p"},
    ]
    out = ideas.clean_ideas(raw, {"revenue"})
    assert [i["title"] for i in out] == ["Top 10 customers", "Repeat customers", "A", "B", "C"]
    assert out[0]["key"] == "idea:top-10-customers" and out[0]["source"] == "idea" and len(out[1]["why"]) <= 160
    assert ideas.clean_ideas(None, set()) == [] and ideas.clean_ideas({"x": 1}, set()) == []


IDEA = {
    "title": "Top cities by revenue",
    "why": "Shows where sales come from",
    "prompt": "Add a bar chart of revenue by city",
    "chart": {"table": "orders", "display": "bar", "metric": "sum", "column": "amount", "group_by": "city"},
}
CHECKED_PROMPT = 'Add a bar chart "Top cities by revenue": sum of amount by city'  # from the checked query


def gives(*lists):
    return FakeModel(
        [
            Turn(calls=[{"name": "give_ideas", "args": {"ideas": lst}}], usage={"input": 900, "output": 80})
            for lst in lists
        ]
    )


def test_opening_a_dashboard_never_calls_gemini_and_ideas_are_made_once(svc, store, mb, alice):
    first = svc.suggestions(alice, 4)
    assert first["ideas"] == [] and first["ideas_fresh"] is False and first["tips"]  # tips are free, at once

    model = gives([IDEA])
    made = svc.make_ideas(alice, 4, model)
    assert [i["title"] for i in made["ideas"]] == ["Top cities by revenue"] and made["ideas_fresh"]
    assert "give_ideas" in str(model.declarations) and "DATA START" in model.system
    assert svc.suggestions(alice, 4)["ideas"] == made["ideas"]  # saved: no new call
    assert svc.make_ideas(alice, 4, FakeModel([]))["ideas"] == made["ideas"]  # still fresh: the model is not asked

    events = [e for e in store.audit_events(alice) if e["action"] == "ideas_made"]
    assert events[0]["details"]["usage"] == {"input": 900, "output": 80}


def test_a_changed_dashboard_hides_old_ideas_and_gets_new_ones(svc, store, mb, alice):
    """Suggestions fit the dashboard as it is now: after a change the old ones are out of date and not shown."""
    svc.make_ideas(alice, 4, gives([IDEA]))
    before = svc.suggestions(alice, 4)["state"]
    mb.cards[50]["name"] = "Average by city (renamed)"  # the dashboard changed
    now = svc.suggestions(alice, 4)
    assert now["ideas"] == [] and not now["ideas_fresh"] and now["state"] != before and now["chips"] == now["tips"][:6]
    again = svc.make_ideas(alice, 4, gives([dict(IDEA, title="Revenue share by payment mode")]))
    assert [i["title"] for i in again["ideas"]] == ["Revenue share by payment mode"]
    assert again["chips"][0]["title"] == "Revenue share by payment mode"  # ideas first, tips after
    assert svc.make_ideas(alice, 4, FakeModel([]))["ideas_fresh"]  # unchanged since: no new call


def test_daily_cap_missing_gemini_and_failures_are_plain_messages(svc, store, mb, alice, monkeypatch):
    with pytest.raises(ServiceError) as e:
        svc.make_ideas(alice, 4, None)
    assert e.value.status == 503 and "LLM_MODEL" in e.value.message

    class Broken:
        def start(self, *a):
            raise RuntimeError("quota exceeded")

    with pytest.raises(ServiceError) as e:
        svc.make_ideas(alice, 4, Broken())
    assert e.value.status == 503 and store.saved_ideas(4) is None

    monkeypatch.setattr(ideas, "IDEAS_PER_DAY", 1)  # the failed try above used today's one call
    with pytest.raises(ServiceError) as e:
        svc.make_ideas(alice, 4, gives([IDEA]))
    assert e.value.status == 429


def test_dismissed_suggestions_stay_hidden_and_used_ones_are_counted(svc, store, mb, alice):
    svc.make_ideas(alice, 4, gives([IDEA]))
    before = svc.suggestions(alice, 4)
    tip, idea = before["tips"][0], before["ideas"][0]
    svc.suggestion_feedback(alice, 4, tip["key"], "dismissed")
    svc.suggestion_feedback(alice, 4, idea["key"], "dismissed")
    after = svc.suggestions(alice, 4)
    assert tip["key"] not in keys(after["tips"]) and after["ideas"] == []
    svc.suggestion_feedback(alice, 4, before["tips"][1]["key"] if len(before["tips"]) > 1 else tip["key"], "used")
    assert any(e["action"] == "idea_used" for e in store.audit_events(alice))
    with pytest.raises(ServiceError):
        svc.suggestion_feedback(alice, 4, tip["key"], "loved")


def test_only_your_own_dashboards(svc, store, mb, alice):
    other = store.sign_in_user(106, "bob2@example.test")["id"]
    for fn in (
        lambda: svc.suggestions(other, 4),
        lambda: svc.make_ideas(other, 4, gives([IDEA])),
        lambda: svc.suggestion_feedback(other, 4, "tip:x", "used"),
    ):
        with pytest.raises(ServiceError) as e:
            fn()
        assert e.value.status == 403


# ---------------------------------------------------------------- next steps that come with a change (same Gemini call)
from tests.helpers import run_agent  # noqa: E402
from tests.test_build import CHARTS  # noqa: E402

NEXT = [
    {"title": "Revenue by city", "why": "Shows where sales come from.", "prompt": "Add a bar chart of revenue by city"},
    {"title": "Payment share", "prompt": "Show payment modes as a pie chart"},
    {"title": "Revenue", "prompt": "Add Revenue"},  # an existing chart: dropped
    {"title": "", "prompt": "no title"},  # junk: dropped
    "not an object",  # junk: dropped
]
RENAME_AND_NEXT = Turn(
    calls=[
        {
            "name": "propose_change",
            "args": {"chart_id": 41, "field": "display", "new_value": "line", "next_steps": NEXT},
        },
    ]
)


def test_next_steps_come_in_the_same_call_and_show_after_approve_with_no_extra_call(svc, store, mb, alice):
    out, model = run_agent(svc, store, alice, 4, [RENAME_AND_NEXT], "make Revenue a line chart", "v3")
    assert len(model.results) == 0  # one Gemini call: the change and its next steps together
    p = out["proposal"]
    assert [s["title"] for s in p["next_steps"]] == ["Revenue by city", "Payment share"]
    assert svc.suggestions(alice, 4)["ideas"] == []  # not before the change is approved
    svc.approve(alice, p["id"])
    s = svc.suggestions(alice, 4)
    assert [(i["title"], i["source"]) for i in s["ideas"]] == [("Revenue by city", "next"), ("Payment share", "next")]
    assert s["ideas_fresh"] is True  # so opening the dashboard asks Gemini for nothing more
    assert svc.make_ideas(alice, 4, FakeModel([]))["ideas"] == s["ideas"]


def test_rejected_changes_bring_no_next_steps(svc, store, mb, alice):
    p = run_agent(svc, store, alice, 4, [RENAME_AND_NEXT], "make Revenue a line chart", "v3")[0]["proposal"]
    svc.reject(alice, p["id"])
    assert svc.suggestions(alice, 4)["ideas"] == []


def test_a_new_dashboard_gets_its_next_steps(svc, store, mb, alice):
    build_and_next = Turn(
        calls=[
            {
                "name": "propose_new_dashboard",
                "args": {"name": "Payments", "charts": CHARTS[:1], "next_steps": NEXT[:2]},
            },
        ]
    )
    p = run_agent(svc, store, alice, 4, [build_and_next], "build a Payments dashboard with orders by mode", "v3")[0][
        "proposal"
    ]
    svc.approve(alice, p["id"])
    did = p["new_dashboard_id"]
    assert [i["title"] for i in svc.suggestions(alice, did)["ideas"]] == ["Revenue by city", "Payment share"]
    assert svc.suggestions(alice, 4)["ideas"] == []  # not on the dashboard the chat started from


def test_next_steps_from_several_calls_are_merged_and_never_reach_the_tools(svc, store, mb, alice):
    two = Turn(calls=[
        {"name": "propose_change", "args": {"chart_id": 41, "field": "display", "new_value": "line", "next_steps": NEXT[:1]}},
        {"name": "propose_change", "args": {"chart_id": 42, "field": "name", "new_value": "Modes", "next_steps": NEXT[:2]}},
    ])  # fmt: skip
    p = run_agent(svc, store, alice, 4, [two], "make Revenue a line chart and call Mode share Modes", "v3")[0][
        "proposal"
    ]
    assert [s["title"] for s in p["next_steps"]] == ["Revenue by city", "Payment share"]  # no repeats
    assert all("next_steps" not in i["args"] for i in p["items"])


def test_a_change_without_next_steps_keeps_working(svc, store, mb, alice):
    only = Turn(calls=[{"name": "propose_change", "args": {"chart_id": 41, "field": "display", "new_value": "line"}}])
    p = run_agent(svc, store, alice, 4, [only], "make Revenue a line chart", "v3")[0]["proposal"]
    assert not p.get("next_steps")
    svc.approve(alice, p["id"])
    assert svc.suggestions(alice, 4)["ideas"] == []


# ---------------------------------------------------------------- an idea that was tried and approved is done
from app.ai.agent import Agent  # noqa: E402

TRY_IT = Turn(calls=[{"name": "propose_change", "args": {"chart_id": 41, "field": "display", "new_value": "bar"}}])


def try_idea(svc, alice, script, idea_key, message="Add a bar chart of revenue by city"):
    return svc.chat(alice, 4, message, Agent(FakeModel(script), "v2"), idea_key)


def test_an_approved_idea_leaves_the_list_and_comes_back_after_undo(svc, store, mb, alice, monkeypatch):
    svc.make_ideas(alice, 4, gives([IDEA]))
    key = svc.suggestions(alice, 4)["ideas"][0]["key"]
    out = try_idea(svc, alice, [TRY_IT], key)
    assert out["proposal"]["idea_key"] == key
    assert keys(svc.suggestions(alice, 4)["ideas"]) == [key]  # not before it is approved
    svc.approve(alice, out["proposal"]["id"])
    assert svc.suggestions(alice, 4)["ideas"] == []
    mb.cards[42]["name"] = "Changed"  # made again later: the same idea is still not offered
    assert svc.make_ideas(alice, 4, gives([IDEA]))["ideas"] == []
    svc.undo(alice, out["proposal"]["id"])
    assert keys(svc.make_ideas(alice, 4, gives([IDEA]))["ideas"]) == [key]  # off the dashboard again: suggested again


def test_a_rejected_idea_stays_and_a_question_first_still_links_the_change(svc, store, mb, alice):
    svc.make_ideas(alice, 4, gives([IDEA]))
    key = svc.suggestions(alice, 4)["ideas"][0]["key"]
    p = try_idea(svc, alice, [TRY_IT], key)["proposal"]
    svc.reject(alice, p["id"])
    assert keys(svc.suggestions(alice, 4)["ideas"]) == [key]
    asked = try_idea(svc, alice, [Turn(text="Which chart should change?")], key)
    assert asked["proposal"] is None
    p = try_idea(svc, alice, [TRY_IT], key, message="Revenue")["proposal"]  # the answer, same idea still tried
    svc.approve(alice, p["id"])
    assert svc.suggestions(alice, 4)["ideas"] == []


def test_next_steps_tried_and_approved_go_too_and_odd_keys_are_ignored(svc, store, mb, alice):
    first = run_agent(svc, store, alice, 4, [RENAME_AND_NEXT], "make Revenue a line chart", "v3")[0]["proposal"]
    svc.approve(alice, first["id"])
    step = svc.suggestions(alice, 4)["ideas"][0]
    p = try_idea(svc, alice, [TRY_IT], step["key"])["proposal"]
    svc.approve(alice, p["id"])
    assert step["key"] not in keys(svc.suggestions(alice, 4)["ideas"])
    area = Turn(calls=[{"name": "propose_change", "args": {"chart_id": 41, "field": "display", "new_value": "area"}}])
    odd = try_idea(svc, alice, [area], "<script>", message="Make Revenue an area chart")["proposal"]
    assert odd["idea_key"] is None


# ---------------------------------------------------------------- chips: checked next steps for the dashboard now
def test_at_most_six_chips_ideas_first_then_tips(svc, store, mb, alice):
    many = [dict(IDEA, title=f"Idea {n}", prompt=f"Add chart {n}") for n in range(8)]
    out = svc.make_ideas(alice, 4, gives(many))
    assert len(out["ideas"]) == 6 and len(out["chips"]) == 6 and all(c["source"] == "idea" for c in out["chips"])
    few = svc.make_ideas  # one idea: tips fill the rest
    mb.cards[50]["name"] = "Renamed"
    out = few(alice, 4, gives([IDEA]))
    assert out["chips"][0]["title"] == IDEA["title"] and len(out["chips"]) == min(6, 1 + len(out["tips"]))


def test_a_suggested_chart_that_cannot_be_built_is_never_shown(svc, store, mb, alice):
    """Live (dashboard 523): "Top Products by Revenue" was suggested and then could not be built."""
    good = dict(IDEA, chart={"table": "orders", "display": "bar",
                             "query": {"metric": "sum", "column": "amount", "group_by": ["city"]}})  # fmt: skip
    no_column = dict(IDEA, title="Revenue by region", prompt="Add revenue by region",
                     chart={"table": "orders", "display": "bar", "query": {"metric": "sum", "column": "amount",
                                                                         "group_by": ["region"]}})  # fmt: skip
    text_sum = dict(IDEA, title="Sum of cities", prompt="x", chart={"table": "orders", "display": "bar",
                    "query": {"metric": "sum", "column": "city", "group_by": ["payment_mode"]}})  # fmt: skip
    no_table = dict(IDEA, title="Revenue by warehouse", prompt="x", chart={"table": "warehouses", "query": {}})
    pie_of_one = dict(IDEA, title="Total revenue pie", prompt="x", chart={"table": "orders", "display": "pie",
                      "query": {"metric": "sum", "column": "amount"}})  # fmt: skip
    plain = dict(IDEA, title="Add a city filter", prompt="Add a City filter to all charts")  # not a new chart
    model = gives([good, no_column, text_sum, no_table, pie_of_one, plain])
    out = svc.make_ideas(alice, 4, model)
    assert [i["title"] for i in out["ideas"]] == [IDEA["title"], "Add a city filter"]
    assert all("chart" not in i for i in out["ideas"])  # the query is for the check only
    assert "TABLES (for new charts)" in model.system and "amount (number)" in model.system


def test_next_steps_follow_the_change_just_made(svc, store, mb, alice):
    p = svc.propose(alice, 4, 41, "name", "Revenue by city", "rename")
    svc.approve(alice, p["id"])
    model = gives([IDEA])
    svc.make_ideas(alice, 4, model)
    assert "LAST CHANGE:" in str(model.history) and "Revenue by city" in str(model.history)


def test_suggested_charts_in_the_flat_shape_are_checked_too(svc, store, mb, alice):
    flat = dict(IDEA, chart={"table": "orders", "display": "bar", "metric": "sum", "column": "amount", "group_by": "city"})
    no_column = dict(IDEA, title="Average by city", prompt="x",
                     chart={"table": "orders", "display": "bar", "metric": "avg", "group_by": "city"})  # fmt: skip
    table_inside = dict(IDEA, title="Orders by mode", prompt="y",
                        chart={"display": "bar", "query": {"table": "orders", "metric": "count",
                                                           "group_by": [{"column": "payment_mode"}]}})  # fmt: skip
    out = svc.make_ideas(alice, 4, gives([flat, no_column, table_inside]))
    assert [i["title"] for i in out["ideas"]] == [IDEA["title"], "Orders by mode"]


def test_a_chip_asks_for_the_chart_that_was_checked_not_the_models_words(svc, store, mb, alice):
    """Live (dashboard 320): the chip said "using products, order_items, and order_reviews tables" (two unrelated
    data sets that cannot be linked); clicking it ended in "cannot be done"."""
    out = svc.make_ideas(alice, 4, gives([dict(IDEA, prompt="Create a bar chart using orders and reviews tables")]))
    assert out["ideas"][0]["prompt"] == CHECKED_PROMPT


def test_a_new_chart_idea_without_a_query_is_never_shown(svc, store, mb, alice):
    bare = {"title": "Customer Satisfaction by Product Category", "why": "Quality",
            "prompt": "Create a bar chart showing average review score by product category"}  # fmt: skip
    plain = {"title": "Add a City filter", "why": "Filter by city", "prompt": "Add a City filter to all charts"}
    out = svc.make_ideas(alice, 4, gives([bare, plain]))
    assert [i["title"] for i in out["ideas"]] == ["Add a City filter"]


def test_ideas_made_under_older_rules_are_made_again(svc, store, mb, alice, monkeypatch):
    svc.make_ideas(alice, 4, gives([IDEA]))
    assert svc.suggestions(alice, 4)["ideas_fresh"]
    monkeypatch.setattr(ideas, "IDEAS_VERSION", "old")
    assert not svc.suggestions(alice, 4)["ideas_fresh"]  # saved before the checks: not shown, asked again
