"""Several changes from one message: one preview of all of them, approved and undone together (all or nothing)."""

import copy

import pytest

from app import changes
from app.ai.agent import Turn
from app.integrations import metabase as m
from app.services.service import public
from tests.fakes import dashcard as fakes_dc
from tests.helpers import expect, run_agent


def calls(*pairs):
    return Turn(calls=[{"name": n, "args": a} for n, a in pairs])


FOUR_ASK = "rename, line chart, payment filter and a heading"
FOUR = calls(
    ("propose_change", {"chart_id": 41, "field": "name", "new_value": "Total revenue"}),
    ("propose_change", {"chart_id": 50, "field": "display", "new_value": "line"}),
    ("propose_add_filter", {"column": "payment_mode", "label": "Payment mode"}),
    ("propose_add_text", {"text": "Sales at a glance", "style": "heading", "position": "top"}),
)


def _diff(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        return [d for k in set(a) | set(b) for d in _diff(a.get(k), b.get(k), f"{path}.{k}")]
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)) and len(a) == len(b):
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in _diff(x, y, f"{path}[{i}]")]
    return [] if a == b else [f"{path}: {a!r} -> {b!r}"]


def same(mb, before):
    """The dashboard and its charts are exactly as before (lists the differences if not)."""
    assert _diff(before, snapshot(mb)) == []


def snapshot(mb):
    dash = dict(copy.deepcopy(mb.dashboards[4]))
    dash["tabs"] = dash.get("tabs") or []  # no tabs = an empty tab list
    return dash, {c: copy.deepcopy(mb.cards[c]) for c in (41, 42, 50)}


def test_four_changes_in_one_message_preview_together_and_approve_and_undo_together(svc, store, mb, alice):
    before = snapshot(mb)
    out, _ = run_agent(svc, store, alice, 4, [FOUR], "rename, line chart, payment filter and a heading")
    p = out["proposal"]
    assert p["kind"] == "bundle" and "4 changes" in out["reply"]
    assert [i["kind"] for i in public(p)["items"]] == ["chart", "chart", "dashboard_edit", "dashboard_edit"]
    same(mb, before)  # nothing live changed

    # the draft is a full copy (its own charts) with all 4 changes
    draft = mb.dashboards[p["draft_id"]]
    copies = [dc["card_id"] for dc in draft["dashcards"] if dc.get("card_id")]
    assert not set(copies) & {41, 42, 50}
    assert "Total revenue" in [mb.cards[c]["name"] for c in copies]
    assert "line" in [mb.cards[c]["display"] for c in copies]
    assert [x["name"] for x in draft["parameters"]] == ["City", "Payment mode"]
    assert any((dc.get("visualization_settings") or {}).get("virtual_card") for dc in draft["dashcards"])

    svc.approve(alice, p["id"])
    assert mb.cards[41]["name"] == "Total revenue" and mb.cards[50]["display"] == "line"
    assert [x["name"] for x in mb.dashboards[4]["parameters"]] == ["City", "Payment mode"]
    assert p["draft_id"] not in mb.dashboards and len(store.backups_for(p["id"])) == 4
    assert set(mb.cards) == {41, 42, 50}  # the draft's chart copies are gone

    svc.undo(alice, p["id"])
    same(mb, before)


def test_one_change_is_still_a_normal_proposal(svc, store, mb, alice):
    out, _ = run_agent(svc, store, alice, 4, [FOUR.__class__(calls=FOUR.calls[:1])], "rename it to Total revenue")
    assert out["proposal"].get("kind", "chart") == "chart"


def test_a_failure_while_approving_undoes_the_changes_already_made(svc, store, mb, alice, monkeypatch):
    before = snapshot(mb)
    p = run_agent(svc, store, alice, 4, [FOUR], FOUR_ASK)[0]["proposal"]

    def broken(q, backup):
        raise m.MetabaseError("Metabase is down")

    monkeypatch.setitem(changes._APPROVE, "dashboard_edit", broken)  # change 3 fails
    expect(502, svc.approve, alice, p["id"])
    same(mb, before)  # changes 1 and 2 were taken back


def test_approve_refuses_when_the_dashboard_changed_since_the_preview(svc, store, mb, alice):
    p = run_agent(svc, store, alice, 4, [FOUR], FOUR_ASK)[0]["proposal"]
    mb.cards[42]["name"] = "Edited by someone"
    assert "changed by someone else" in expect(409, svc.approve, alice, p["id"])
    assert mb.cards[41]["name"] == "Revenue"


def test_undo_refuses_after_a_newer_edit(svc, store, mb, alice):
    p = run_agent(svc, store, alice, 4, [FOUR], FOUR_ASK)[0]["proposal"]
    svc.approve(alice, p["id"])
    mb.cards[42]["name"] = "Edited later"
    expect(409, svc.undo, alice, p["id"])


def test_two_changes_to_the_same_thing_keep_the_last(svc, store, mb, alice):
    turn = calls(
        ("propose_change", {"chart_id": 41, "field": "name", "new_value": "A"}),
        ("propose_change", {"chart_id": 41, "field": "name", "new_value": "B"}),
    )
    p = run_agent(svc, store, alice, 4, [turn], "rename Revenue to A, no, B")[0]["proposal"]
    assert p.get("kind", "chart") == "chart" and p["new"] == "B"


def test_a_new_chart_and_a_tab_for_it_in_one_bundle(svc, store, mb, alice):
    turn = calls(
        ("propose_add_tab", {"name": "Trends", "chart_ids": [50]}),
        (
            "propose_new_chart",
            {
                "title": "Orders by payment",
                "display": "bar",
                "table": "orders",
                "query": {"metric": "count", "group_by": ["payment_mode"]},
            },
        ),
    )
    before = snapshot(mb)
    p = run_agent(svc, store, alice, 4, [turn], "a Trends tab with Avg by city, and a chart of orders by payment")[0][
        "proposal"
    ]
    assert p["kind"] == "bundle"
    svc.approve(alice, p["id"])
    tabs = [t["name"] for t in mb.dashboards[4]["tabs"]]
    names = [mb.cards[dc["card_id"]]["name"] for dc in mb.dashboards[4]["dashcards"] if dc.get("card_id")]
    assert tabs == ["Overview", "Trends"] and "Orders by payment" in names
    svc.undo(alice, p["id"])
    same(mb, before)
    assert set(mb.cards) == {41, 42, 50}


def test_a_first_tab_called_overview_gets_the_new_charts_and_the_old_charts_go_on_main(svc, store, mb, alice):
    # the reported chat: a dashboard without tabs, "add a new tab with two charts", Gemini names the tab "Overview".
    # The current charts used to go on a first tab also called "Overview", and the new charts landed there.
    chart = {"table": "orders", "display": "bar", "tab": "Overview"}
    turn = calls(
        ("propose_add_tab", {"name": "Overview", "chart_ids": []}),
        ("propose_new_chart", dict(chart, title="Orders by city", query={"metric": "count", "group_by": ["city"]})),
        (
            "propose_new_chart",
            dict(chart, title="Orders by payment", query={"metric": "count", "group_by": ["payment_mode"]}),
        ),
    )
    p = run_agent(svc, store, alice, 4, [turn], "add a new tab Overview with two charts")[0]["proposal"]
    assert "Main (all current charts), Overview (empty)" in str(p["items"][0]["new"])
    svc.approve(alice, p["id"])
    dash = mb.dashboards[4]
    tabs = {t["name"]: t["id"] for t in dash["tabs"]}
    on = {mb.cards[dc["card_id"]]["name"]: dc["dashboard_tab_id"] for dc in dash["dashcards"] if dc.get("card_id")}
    assert list(tabs) == ["Main", "Overview"]
    assert on["Orders by city"] == on["Orders by payment"] == tabs["Overview"]
    assert {on[mb.cards[c]["name"]] for c in (41, 42, 50)} == {tabs["Main"]}


def test_an_older_tab_proposal_without_a_first_tab_name_still_never_doubles_a_name():
    from app.changes.dashboard import _add_tab

    tabs, cards = _add_tab([], [{"id": 1, "row": 0, "col": 0, "size_y": 4}], {"name": "overview"}, lambda cid: None)
    assert [t["name"] for t in tabs] == ["Main", "overview"] and cards[0]["dashboard_tab_id"] == tabs[0]["id"]
    tabs, _ = _add_tab([], [], {"name": "Trends"}, lambda cid: None)
    assert [t["name"] for t in tabs] == ["Overview", "Trends"]


def test_a_failing_part_goes_back_to_gemini_and_the_rest_is_previewed(svc, store, mb, alice):
    first = calls(
        ("propose_change", {"chart_id": 41, "field": "name", "new_value": "Total revenue"}),
        ("propose_change", {"chart_id": 999, "field": "name", "new_value": "X"}),
        ("propose_change", {"chart_id": 50, "field": "display", "new_value": "line"}),
    )
    out, model = run_agent(
        svc,
        store,
        alice,
        4,
        [first, Turn(text="Which chart did you mean for the third change?")],
        "rename two charts and make one a line chart",
    )
    p = out["proposal"]
    assert p["kind"] == "bundle" and len(p["items"]) == 2
    assert "Which chart" in out["reply"] and "error" in model.results[0][1]["response"]


def test_a_new_dashboard_is_previewed_on_its_own_and_the_rest_is_named(svc, store, mb, alice):
    turn = calls(
        ("propose_change", {"chart_id": 41, "field": "name", "new_value": "Total revenue"}),
        (
            "propose_new_dashboard",
            {
                "name": "Marketing",
                "charts": [
                    {
                        "title": "x",
                        "display": "bar",
                        "table": "orders",
                        "query": {"metric": "count", "group_by": ["city"]},
                    }
                ],
            },
        ),
    )
    out, _ = run_agent(
        svc, store, alice, 4, [turn], "rename Revenue to Total revenue, and a Marketing one with orders by city"
    )
    assert out["proposal"]["kind"] == "new_dashboard"
    assert "left out" in out["reply"] and "Total revenue" in out["reply"] and "after you approve" in out["reply"]
    assert mb.cards[41]["name"] == "Revenue"  # the rename was not done


def test_a_chart_type_that_splits_needs_something_to_split_by(svc, store, mb, alice):
    no_split = calls(
        ("propose_new_chart", {"title": "Orders", "display": "pie", "table": "orders", "query": {"metric": "count"}})
    )
    out, model = run_agent(svc, store, alice, 4, [no_split, Turn(text="Split by what?")])
    assert out["proposal"] is None and "needs something to split by" in model.results[0][0]["response"]["error"]


def test_a_looked_up_chart_is_not_previewed_before_gemini_has_read_it(svc, store, mb, alice):
    first = calls(
        ("get_query", {"chart_id": 50}), ("propose_change", {"chart_id": 41, "field": "display", "new_value": "bar"})
    )
    second = calls(
        ("propose_change", {"chart_id": 41, "field": "display", "new_value": "bar"}),
        ("propose_change", {"chart_id": 50, "field": "name", "new_value": "Top cities"}),
    )
    out, model = run_agent(svc, store, alice, 4, [first, second], "bar chart for one, and rename the other Top cities")
    assert len(model.results) == 1  # the query was sent back to Gemini first
    assert out["proposal"]["kind"] == "bundle" and len(out["proposal"]["items"]) == 2


@pytest.mark.parametrize("n", [13])
def test_at_most_six_changes(svc, store, mb, alice, n):
    turn = calls(
        *[("propose_add_text", {"text": f"Note {i}", "style": "text", "position": "bottom"}) for i in range(n)]
    )
    out, model = run_agent(svc, store, alice, 4, [turn, Turn(text="That is too many at once.")])
    assert out["proposal"] is None and "At most 12" in model.results[0][0]["response"]["error"]


def test_unticking_changes_previews_only_the_rest(svc, store, mb, alice):
    p = run_agent(svc, store, alice, 4, [FOUR], FOUR_ASK)[0]["proposal"]
    q = svc.keep_only(alice, p["id"], [0, 2])
    assert q["kind"] == "bundle" and len(q["items"]) == 2 and q["id"] != p["id"]
    assert store.get_proposal(p["id"])["status"] == "superseded" and p["draft_id"] not in mb.dashboards
    svc.approve(alice, q["id"])
    assert mb.cards[41]["name"] == "Total revenue" and mb.cards[50]["display"] == "bar"
    assert [x["name"] for x in mb.dashboards[4]["parameters"]] == ["City", "Payment mode"]


def test_keeping_one_change_makes_it_a_normal_proposal(svc, store, mb, alice):
    p = run_agent(svc, store, alice, 4, [FOUR], FOUR_ASK)[0]["proposal"]
    assert "at least one" in expect(400, svc.keep_only, alice, p["id"], [])
    q = svc.keep_only(alice, p["id"], [1])
    assert q.get("kind", "chart") == "chart" and q["new"] == "line"


def _chart(title, display, query, tab=None):
    args = {"title": title, "display": display, "table": "orders", "query": query}
    return ("propose_new_chart", dict(args, tab=tab) if tab else args)


def test_new_charts_go_on_the_tab_added_in_the_same_message(svc, store, mb, alice):
    """The real case: "add a few charts on a new tab" put the tab in place but the charts on the first tab."""
    mb.dashboards[4]["tabs"] = [{"id": 1, "name": "Tab 1", "position": 0}, {"id": 2, "name": "New Tab", "position": 1}]
    for dc in mb.dashboards[4]["dashcards"]:
        dc["dashboard_tab_id"] = 1
    turn = calls(
        ("propose_add_tab", {"name": "Sales Breakdown"}),
        _chart(
            "Revenue by City", "bar", {"metric": "sum", "column": "amount", "group_by": ["city"]}, "Sales Breakdown"
        ),
        _chart(
            "Monthly Revenue",
            "line",
            {"metric": "sum", "column": "amount", "group_by": ["created_at"]},
            "sales breakdown",
        ),
        _chart("Orders by Payment Mode", "pie", {"metric": "count", "group_by": ["payment_mode"]}, "Sales Breakdown"),
    )
    p = run_agent(svc, store, alice, 4, [turn], "add a few charts on a new tab Sales Breakdown")[0]["proposal"]
    assert 'on the "Sales Breakdown" tab' in public(p)["summary"]
    svc.approve(alice, p["id"])
    d = mb.dashboards[4]
    tab = next(t["id"] for t in d["tabs"] if t["name"] == "Sales Breakdown")
    new = [dc for dc in d["dashcards"] if dc["card_id"] not in (41, 42, 50)]
    assert len(new) == 3 and all(dc["dashboard_tab_id"] == tab for dc in new)
    places = sorted((dc["row"], dc["col"]) for dc in new)
    assert places[:2] == [(0, 0), (0, 12)] and places[2][1] == 0  # two side by side, the third below
    assert all(dc["dashboard_tab_id"] == 1 for dc in d["dashcards"] if dc["card_id"] in (41, 42, 50))


def test_a_new_chart_for_a_tab_that_does_not_exist_goes_back_to_gemini(svc, store, mb, alice):
    turn = calls(_chart("X", "bar", {"metric": "count", "group_by": ["city"]}, "Nowhere"))
    out, model = run_agent(svc, store, alice, 4, [turn, Turn(text="Should I add a Nowhere tab first?")])
    assert out["proposal"] is None and set(mb.cards) == {41, 42, 50}
    assert 'no tab called "Nowhere"' in model.results[0][0]["response"]["error"]


def test_gemini_is_told_the_tab_names(svc, store, mb, alice):
    mb.dashboards[4]["tabs"] = [{"id": 1, "name": "Tab 1", "position": 0}, {"id": 2, "name": "New Tab", "position": 1}]
    for dc in mb.dashboards[4]["dashcards"]:
        dc["dashboard_tab_id"] = 1
    for version in ("v1", "v2"):
        model = run_agent(svc, store, alice, 4, [Turn(text="Which one?")], version=version)[1]
        assert (
            '"New Tab" (0 charts): empty' in model.system
            and '"Tab 1" (' in model.system
            and "): Revenue" in model.system
        )


def test_maximize_every_chart_on_both_tabs(svc, store, mb, alice):
    """The real case: 6 charts on 2 tabs, full width + taller each = 12 changes; Gemini sent the ids as text."""
    d = mb.dashboards[4]
    d["tabs"] = [{"id": 1, "name": "Tab 1", "position": 0}, {"id": 2, "name": "Tab 2", "position": 1}]
    for cid in (60, 61, 62):
        mb.cards[cid] = dict(copy.deepcopy(mb.cards[41]), id=cid, name=f"Chart {cid}")
    d["dashcards"] = [
        dict(fakes_dc(i, cid, row, col), dashboard_tab_id=tab)
        for i, (cid, tab, row, col) in enumerate(
            [(41, 1, 0, 0), (42, 1, 0, 12), (50, 1, 4, 0), (60, 1, 4, 12), (61, 2, 0, 0), (62, 2, 0, 12)], 1
        )
    ]
    for dc in d["dashcards"]:
        dc["size_x"], dc["size_y"] = 12, 4
    ids = [41, 42, 50, 60, 61, 62]
    turn = calls(
        *[("propose_layout", {"chart_id": str(c), "action": a}) for c in ids for a in ("full_width", "taller")]
    )
    p = run_agent(svc, store, alice, 4, [turn])[0]["proposal"]
    assert p["kind"] == "bundle" and len(p["items"]) == 12
    second = public(p)["items"][1]  # the "taller" line shows the chart after it was made full width
    assert second["old"].startswith("24 of 24 columns wide") and "6 rows tall" in second["new"]
    svc.approve(alice, p["id"])
    sizes = {
        dc["card_id"]: (dc["size_x"], dc["size_y"], dc["dashboard_tab_id"]) for dc in mb.dashboards[4]["dashcards"]
    }
    assert all(sizes[c][:2] == (24, 6) for c in ids), sizes
    assert [sizes[c][2] for c in ids] == [1, 1, 1, 1, 2, 2]  # every chart stays on its own tab


# ---------------------------------------------------------------- guesses are refused; Gemini must ask
@pytest.mark.parametrize("version", ["v1", "v2", "v3"])
def test_it_with_no_chart_named_is_sent_back_to_ask(svc, store, mb, alice, version):
    guess = calls(("propose_change", {"chart_id": 41, "field": "display", "new_value": "line"}))
    out, model = run_agent(
        svc, store, alice, 4, [guess, Turn(text="Which chart do you mean?")], "make it a line chart", version
    )
    assert out["proposal"] is None and "which chart" in model.results[0][0]["response"]["error"].lower()


@pytest.mark.parametrize(
    "message", ["make Revenue a line chart", "make all charts line charts", "make the pie chart a line chart"]
)
def test_a_named_chart_is_not_a_guess(svc, store, mb, alice, message):
    change = calls(("propose_change", {"chart_id": 41, "field": "display", "new_value": "line"}))
    out, _ = run_agent(svc, store, alice, 4, [change], message)
    assert out["proposal"] is not None


def test_it_after_the_chart_was_named_in_the_chat_is_fine(svc, store, mb, alice):
    store.add_message(alice, 4, "user", "what does Revenue show?")
    store.add_message(alice, 4, "assistant", "Revenue shows the sum of amount per month.")
    change = calls(("propose_change", {"chart_id": 41, "field": "display", "new_value": "line"}))
    out, _ = run_agent(svc, store, alice, 4, [change], "make it a line chart")
    assert out["proposal"] is not None


@pytest.mark.parametrize("version", ["v1", "v2", "v3"])
def test_a_filter_the_user_never_mentioned_is_sent_back_to_ask(svc, store, mb, alice, version):
    guess = calls(("propose_add_filter", {"column": "payment_mode", "label": "Payment mode"}))
    out, model = run_agent(svc, store, alice, 4, [guess, Turn(text="Filter on what?")], "add a filter", version)
    assert out["proposal"] is None and "what to filter by" in model.results[0][0]["response"]["error"]
    ok = calls(("propose_add_filter", {"column": "payment_mode", "label": "Payment mode"}))
    assert run_agent(svc, store, alice, 4, [ok], "add a filter for payment type")[0]["proposal"] is not None


@pytest.mark.parametrize("version", ["v1", "v2", "v3"])
def test_renaming_a_chart_when_the_tabs_were_asked_is_sent_back(svc, store, mb, alice, version):
    """The real chat: "can you rename the tabs?" -> "which?" -> "first should be First Tab ..." -> renamed a chart."""
    mb.dashboards[4]["tabs"] = [{"id": 7, "name": "Tab 1", "position": 0}, {"id": 8, "name": "Tab 2", "position": 1}]
    for dc in mb.dashboards[4]["dashcards"]:
        dc["dashboard_tab_id"] = 7
    store.add_message(alice, 4, "user", "can you remane the tabs?")
    store.add_message(alice, 4, "assistant", "Which tab would you like to rename, and what should the new name be?")
    wrong = calls(("propose_change", {"chart_id": 41, "field": "name", "new_value": "First Tab"}))
    right = calls(("propose_rename", {"renames": [{"what": "tab", "name": "Tab 1", "new_name": "First Tab"},
                                                  {"what": "tab", "name": "Tab 2", "new_name": "Second Tab"}]}))  # fmt: skip
    out, model = run_agent(
        svc, store, alice, 4, [wrong, right], "first should be First Tab second should be Second Tab", version
    )
    assert "not chart titles" in model.results[0][0]["response"]["error"]
    assert out["proposal"]["edit"]["type"] == "rename" and mb.cards[41]["name"] == "Revenue"


def test_a_chart_named_in_the_message_can_still_be_renamed_near_tab_talk(svc, store, mb, alice):
    change = calls(("propose_change", {"chart_id": 41, "field": "name", "new_value": "Sales"}))
    out, _ = run_agent(svc, store, alice, 4, [change], "rename Revenue to Sales, it is on the first tab")
    assert out["proposal"] is not None


# ---------------------------------------------------------------- the reported chat on a new dashboard
@pytest.mark.parametrize("version", ["v1", "v2", "v3"])
def test_removing_charts_when_filters_were_asked_is_sent_back(svc, store, mb, alice, version):
    ids = [dc["card_id"] for dc in mb.dashboards[4]["dashcards"]]
    wrong = calls(*[("propose_layout", {"chart_id": c, "action": "remove"}) for c in ids])
    right = calls(("propose_remove_filter", {"filter_names": ["City"]}))
    msg = "i want to remove both filters permenantly from the dashboard"
    out, model = run_agent(svc, store, alice, 4, [wrong, right], msg, version)
    assert "not charts" in model.results[0][0]["response"]["error"]
    assert out["proposal"]["edit"]["type"] == "remove_filter" and "confirm" not in out["reply"].lower()


def test_a_new_dashboard_only_gets_filters_that_were_asked_for(svc, store, mb, alice):
    store.add_message(alice, 4, "user", "regional performance, not sure")
    store.add_message(
        alice, 4, "assistant", "Here is my plan:\n1. Regional: a new dashboard\n2. Orders by city: count by city"
    )
    chart = {
        "title": "Orders by city",
        "display": "bar",
        "table": "orders",
        "query": {"metric": "count", "group_by": ["city"]},
    }
    extra = calls(("propose_new_dashboard", {"name": "Regional", "charts": [chart], "filters": [{"column": "city"}]}))
    plain = calls(("propose_new_dashboard", {"name": "Regional", "charts": [chart]}))
    out, model = run_agent(svc, store, alice, 4, [extra, plain], "yes works", "v3")
    assert "did not ask for a" in model.results[0][0]["response"]["error"]
    assert out["proposal"]["new_filters"] == []


def test_filters_in_the_request_are_kept(svc, store, mb, alice):
    chart = {
        "title": "Orders by city",
        "display": "bar",
        "table": "orders",
        "query": {"metric": "count", "group_by": ["city"]},
    }
    turn = calls(("propose_new_dashboard", {"name": "Regional", "charts": [chart], "filters": [{"column": "city"}]}))
    out, _ = run_agent(
        svc, store, alice, 4, [turn], "new dashboard Regional with orders by city and a City filter", "v3"
    )
    assert [f["name"] for f in out["proposal"]["new_filters"]] == ["City"]


def test_the_new_dashboards_chat_starts_with_what_was_built(svc, store, mb, alice):
    chart = {
        "title": "Orders by city",
        "display": "bar",
        "table": "orders",
        "query": {"metric": "count", "group_by": ["city"]},
    }
    turn = calls(("propose_new_dashboard", {"name": "Regional", "charts": [chart]}))
    p = run_agent(svc, store, alice, 4, [turn], "new dashboard Regional with orders by city", "v3")[0]["proposal"]
    svc.approve(alice, p["id"])
    first = store.messages(alice, p["new_dashboard_id"])[0]
    assert first["role"] == "assistant" and first["content"].startswith("I built this dashboard from your request")
    assert "Orders by city" in first["content"]


def test_a_waiting_new_chart_is_kept_when_another_chart_is_changed(svc, store, mb, alice):
    """BUG-13: a new chart left in the preview was closed as "replaced" by a change to a different chart."""
    chart = {"tool": "propose_new_chart", "title": "Orders by city", "display": "bar", "table": "orders",
             "query": {"metric": "count", "group_by": ["city"]}}  # fmt: skip
    first = svc.propose_many(alice, 4, [chart])
    second = svc.propose_many(alice, 4, [{"tool": "propose_add_text", "text": "Notes", "style": "text",
                                          "position": "bottom"}])  # fmt: skip
    assert second["kind"] == "bundle" and [i["kind"] for i in second["items"]] == ["new_chart", "dashboard_edit"]
    assert "Still in this preview from before" in second["warnings"][0]
    assert store.get_proposal(first["id"])["status"] == "superseded"
    svc.approve(alice, second["id"])
    assert any(c["name"] == "Orders by city" for c in mb.cards.values())


def test_a_corrected_new_chart_still_replaces_the_first(svc, store, mb, alice):
    chart = {"tool": "propose_new_chart", "title": "Orders by city", "display": "bar", "table": "orders",
             "query": {"metric": "count", "group_by": ["city"]}}  # fmt: skip
    svc.propose_many(alice, 4, [chart])
    again = svc.propose_many(alice, 4, [dict(chart, display="line")])
    assert again["kind"] == "new_chart"


def test_recent_changes_show_each_part_of_a_bundle_with_its_old_value(svc, store, mb, alice):
    """BUG-48: "undo only the Review Scores rename" could not be done: the AI did not see the old title."""
    from app.ai import contexts

    p = run_agent(svc, store, alice, 4, [FOUR], FOUR_ASK)[0]["proposal"]
    svc.approve(alice, p["id"])
    text = contexts._recent_changes(svc, alice, 4)
    assert "4 changes in one -> APPROVED" in text and 'Revenue: title "Revenue" -> "Total revenue"' in text
    assert "the exact old value" in text


def test_a_title_put_back_is_the_exact_old_one(svc, mb, alice):
    mb.cards[41]["name"] = "City Revenue"
    """BUG-48 live: "undo only the rename" restored "Orders Over Time" for the old "Orders over Time"."""
    from app.ai import tools

    ctx = svc.context(alice, [4])
    ctx.said = "undo only the rename, keep the colour"
    ctx.earlier = 'RECENT CHANGES: 1. title "Revenue by city" -> "City Revenue"'
    out = tools.run_tool(ctx, "propose_change", {"chart_id": 41, "field": "name", "new_value": "Revenue By City"})
    assert "proposal_id" in out, out
    assert ctx.proposals[out["proposal_id"]]["new"] == "Revenue by city"
    ctx.said = "rename it to Revenue By City"  # typed by the user: kept as typed
    out = tools.run_tool(ctx, "propose_change", {"chart_id": 41, "field": "name", "new_value": "Revenue By City"})
    assert ctx.proposals[out["proposal_id"]]["new"] == "Revenue By City"


def test_no_value_is_shown_as_empty_not_none():
    """BUG-45: a description with no old value was "None" in the reply while the panel said "(empty)"."""
    from app.services.service import public

    p = {"id": "x", "kind": "chart", "chart_id": 41, "chart_name": "Revenue", "field": "description",
         "old": None, "new": "Sales by city", "status": "pending", "dashboard_id": 4}  # fmt: skip
    assert public(p)["summary"] == 'Revenue: description (empty) -> "Sales by city"'
