"""Dashboard-filter changes: draft dashboard preview, approve, stale check, undo; also through the Gemini loop."""

import pytest

from app.ai import tools
from app.ai.agent import Turn
from app.integrations import metabase as m
from tests import fakes
from tests.helpers import call, expect, run_agent


@pytest.fixture
def mb(monkeypatch):
    return fakes.use(
        monkeypatch,
        fakes.FakeMetabase(
            cards={40: fakes.card(40, "Revenue")},
            dashboards={
                4: {
                    "id": 4,
                    "name": "Sales Overview",
                    "dashcards": [fakes.dashcard(1, 40)],
                    "parameters": [
                        {"id": "p-city", "name": "City", "slug": "city", "type": "string/=", "default": None},
                        {"id": "p-date", "name": "Date", "slug": "date", "type": "date/all-options"},
                        {"id": "p-qty", "name": "Min Qty", "slug": "qty", "type": "number/>="},
                    ],
                },
                6: {
                    "id": 6,
                    "name": "Marketing",
                    "dashcards": [],
                    "parameters": [{"id": "p-ch", "name": "Channel", "slug": "ch", "type": "string/="}],
                },
            },
            param_values={"p-city": ["Mumbai", "Delhi", "Pune"]},
        ),
    )


def test_filters_listed_and_bad_requests_refused(svc, mb, alice, bob):
    ctx = svc.context(alice, [4])
    names = [f["name"] for f in tools.run_tool(ctx, "list_filters", {"dashboard_id": 4})["filters"]]
    assert names == ["City", "Date", "Min Qty"]
    assert tools.run_tool(ctx, "list_filters", {"dashboard_id": 6})["error"]  # not alice's

    def error(name, value):
        args = {"dashboard_id": 4, "filter_name": name, "new_value": value}
        return tools.run_tool(ctx, "propose_filter", args)["error"]

    assert "no filter called" in error("Region", "x")
    assert "not a value" in error("City", "Atlantis")
    assert "already" in error("City", "all")
    assert "not a period this app can read" in error("Date", "someday")
    assert "not a number" in error("Min Qty", "lots")


def test_preview_is_a_draft_dashboard_and_live_is_untouched(svc, mb, alice):
    p = svc.propose_filter(alice, 4, "city", "mumbai", "show only Mumbai")  # name and case are forgiving
    assert p["kind"] == "filter" and p["new"] == "Mumbai" and p["old"] == "All values"
    assert p["draft_id"] in mb.dashboards and p["draft_id"] != 4
    assert mb.default_of(p["draft_id"], "p-city") == ["Mumbai"] and mb.default_of(4, "p-city") is None
    assert mb.dashboards[p["draft_id"]]["name"].startswith("[Draft]")


def test_only_the_owner_can_view_the_draft_dashboard(svc, mb, alice, bob):
    p = svc.propose_filter(alice, 4, "City", "Mumbai", "x")
    assert svc.embed_token(alice, "dashboard", p["draft_id"])
    expect(403, svc.embed_token, bob, "dashboard", p["draft_id"])
    expect(403, svc.embed_token, alice, "question", p["draft_id"])  # a dashboard draft is not a chart draft


def test_new_proposal_supersedes_the_old_one_and_deletes_its_draft(svc, store, mb, alice):
    p = svc.propose_filter(alice, 4, "City", "Mumbai", "show only Mumbai")
    p2 = svc.propose_filter(alice, 4, "City", "Delhi", "actually Delhi")
    assert p["draft_id"] not in mb.dashboards and p2["draft_id"] in mb.dashboards
    assert store.get_proposal(p["id"])["status"] == "superseded"


def test_reject_deletes_the_draft_dashboard(svc, mb, alice):
    p = svc.propose_filter(alice, 4, "City", "Delhi", "x")
    svc.reject(alice, p["id"])
    assert p["draft_id"] not in mb.dashboards and mb.default_of(4, "p-city") is None


def test_approve_applies_with_backup_and_undo_restores(svc, store, mb, alice):
    p = svc.propose_filter(alice, 4, "City", "Pune", "Pune please")
    out = svc.approve(alice, p["id"])
    assert out["status"] == "applied" and mb.default_of(4, "p-city") == ["Pune"] and p["draft_id"] not in mb.dashboards
    assert [b["name"] for b in store.backups_for(p["id"])] == ["dashboard_4"]
    assert len(mb.dashboards[4]["parameters"]) == 3  # other filters kept
    svc.undo(alice, p["id"])
    assert mb.default_of(4, "p-city") is None


def test_stale_filter_blocks_approve(svc, store, mb, alice):
    p = svc.propose_filter(alice, 4, "City", "Mumbai", "x")
    mb.dashboards[4]["parameters"][0]["default"] = ["Delhi"]  # someone else changed it
    expect(409, svc.approve, alice, p["id"])
    assert store.get_proposal(p["id"])["status"] == "stale" and mb.default_of(4, "p-city") == ["Delhi"]


def test_undo_refuses_to_overwrite_a_newer_edit(svc, mb, alice):
    p = svc.propose_filter(alice, 4, "City", "Mumbai", "x")
    svc.approve(alice, p["id"])
    mb.dashboards[4]["parameters"][0]["default"] = ["Pune"]
    expect(409, svc.undo, alice, p["id"])
    assert mb.default_of(4, "p-city") == ["Pune"]


def test_clear_date_and_number_filters(svc, mb, alice):
    mb.dashboards[4]["parameters"][0]["default"] = ["Mumbai"]
    pc = svc.propose_filter(alice, 4, "City", "all", "clear")
    svc.approve(alice, pc["id"])
    assert mb.default_of(4, "p-city") is None
    pd = svc.propose_filter(alice, 4, "Date", "Past 30 days", "x")
    assert mb.default_of(pd["draft_id"], "p-date") == "past30days"
    svc.approve(alice, pd["id"])
    pq = svc.propose_filter(alice, 4, "Min Qty", "5", "x")
    assert mb.default_of(pq["draft_id"], "p-qty") == [5]
    svc.reject(alice, pq["id"])


def test_failed_preview_leaves_no_stray_draft_dashboard(svc, store, mb, alice, monkeypatch):
    before = set(mb.dashboards)
    real = m.update_dashboard

    def boom(did, fields):
        if did not in (4, 6):
            raise m.MetabaseError("boom")
        return real(did, fields)

    monkeypatch.setattr(m, "update_dashboard", boom)
    expect(502, svc.propose_filter, alice, 4, "City", "Delhi", "x")
    assert set(mb.dashboards) == before and not store.pending_for(alice, 4)


def test_expired_drafts_cleaned_up_and_other_users_dashboards_refused(svc, mb, alice, bob):
    old = svc.propose_filter(alice, 4, "City", "Delhi", "x")
    assert svc.cleanup(-1) == 1 and old["draft_id"] not in mb.dashboards
    expect(403, svc.propose_filter, alice, 6, "Channel", "x", "x")


# ---- through the Gemini loop (scripted model)


def test_gemini_lists_filters_then_proposes(svc, store, mb, alice):
    script = [
        call("list_filters", dashboard_id=4),
        call("propose_filter", dashboard_id=4, filter_name="City", new_value="Mumbai"),
    ]
    out, model = run_agent(svc, store, alice, 4, script, "show only Mumbai")
    p = out["proposal"]
    assert p and p["kind"] == "filter" and p["new"] == "Mumbai" and p["draft_id"] in mb.dashboards
    assert mb.default_of(4, "p-city") is None
    assert [f["name"] for f in model.results[0][0]["response"]["filters"]] == ["City", "Date", "Min Qty"]
    assert "list_filters" in model.system


def test_gemini_unknown_value_goes_back_as_an_error(svc, store, mb, alice):
    script = [
        call("propose_filter", dashboard_id=4, filter_name="City", new_value="Atlantis"),
        Turn(text="I could not find Atlantis. Try Mumbai, Delhi or Pune."),
    ]
    out, model = run_agent(svc, store, alice, 4, script, "show Atlantis")
    assert out["proposal"] is None and "not a value" in model.results[0][0]["response"]["error"]


def test_gemini_cannot_aim_at_another_dashboard(svc, store, mb, alice, bob):
    script = [
        call("list_filters", dashboard_id=6),
        call("propose_filter", dashboard_id=6, filter_name="Channel", new_value="x"),
        Turn(text="I can only help with this dashboard."),
    ]
    out, model = run_agent(svc, store, alice, 4, script, "other")
    assert out["proposal"] is None
    assert model.results[0][0]["response"]["dashboard_id"] == 4  # guessed id replaced by the open one
    assert "error" in model.results[1][0]["response"]  # dashboard 6's filter is not here


def test_undo_puts_back_only_this_filter(svc, mb, alice):
    p = svc.propose_filter(alice, 4, "City", "Mumbai")
    svc.approve(alice, p["id"])
    assert mb.default_of(4, "p-city") == ["Mumbai"]
    # someone sets another filter in Metabase afterwards: Undo must keep it
    next(x for x in mb.dashboards[4]["parameters"] if x["id"] == "p-qty")["default"] = [5]
    svc.undo(alice, p["id"])
    assert mb.default_of(4, "p-city") is None
    assert mb.default_of(4, "p-qty") == [5]


# ---------------------------------------------------------------- BUG-20 / BUG-38: the period the user named
def test_last_12_months_is_never_saved_as_last_year(svc, store, mb, alice):
    """Reported (QA T85, T155): "default the last 12 months" became "lastyear", twice."""
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_filter", "args": {"dashboard_id": 4, "filter_name": "Date", "new_value": "lastyear"}}]),
        Turn(calls=[{"name": "propose_filter",
                     "args": {"dashboard_id": 4, "filter_name": "Date", "new_value": "past 12 months"}}]),
        Turn(text="ok"),
    ], "set the date filter default to the last 12 months")  # fmt: skip
    err = model.results[0][0]["response"]["error"]
    assert "asked for the last 12 months" in err and "the last year" in err
    p = res["proposal"]
    assert mb.default_of(p["draft_id"], "p-date") == "past12months" and p["new"] == "the last 12 months"


def test_a_named_year_or_month_is_saved_as_that_period(svc, store, mb, alice):
    for said, value, stored, shown in [
        ("show only 2017 by default", "2017", "2017-01-01~2017-12-31", "2017"),
        ("default to March 2018", "March 2018", "2018-03-01~2018-03-31", "March 2018"),
    ]:
        res, model = run_agent(svc, store, alice, 4, [
            Turn(calls=[{"name": "propose_filter", "args": {"dashboard_id": 4, "filter_name": "Date", "new_value": "thisyear"}}]),
            Turn(calls=[{"name": "propose_filter", "args": {"dashboard_id": 4, "filter_name": "Date", "new_value": value}}]),
            Turn(text="ok"),
        ], said)  # fmt: skip
        assert f"asked for {shown}" in model.results[0][0]["response"]["error"]
        assert mb.default_of(res["proposal"]["draft_id"], "p-date") == stored and res["proposal"]["new"] == shown
        svc.reject(alice, res["proposal"]["id"])
