"""A preview that changes only a few charts shows just those charts; the whole dashboard otherwise (asked by the user:
with 20 charts on a dashboard the change had to be found by scrolling)."""

from app.services.service import public
from tests.helpers import run_agent
from tests.test_build import COUNT, build, mb  # noqa: F401  (the same fake Sales dashboard 4)
from tests.test_bundle import FOUR, calls


def test_a_new_chart_previews_on_its_own(svc, store, mb, alice):
    p = build(svc, alice, "propose_new_chart", title="Orders", display="bar", table="orders", query=COUNT)
    assert public(p)["focus"] == [{"name": "Orders", "before": None, "after": p["new_card_id"]}]
    assert p["new_card_id"] in store.pending_focus(alice)  # its embed is allowed
    assert ("card", p["new_card_id"]) in [c[:2] for c in mb.embedding_calls]  # and turned on (live: "not enabled")
    assert store.get_proposal(p["id"])["focus"] == public(p)["focus"]  # kept for "Review" later
    svc.reject(alice, p["id"])
    assert not store.pending_focus(alice) and public(store.get_proposal(p["id"]))["focus"] is None


def test_a_copy_of_a_chart_previews_on_its_own(svc, mb, alice):
    p = build(svc, alice, "propose_duplicate_chart", chart_id=50)
    assert [(c["before"], c["after"]) for c in p["focus"]] == [(None, p["new_card_id"])]


def test_a_dashboard_filter_default_shows_the_whole_dashboard(svc, mb, alice):
    """The chart alone would not get the default value: it would look different from the real result."""
    mb.dashboards[4]["parameters"][0]["default"] = ["Pune"]
    p = build(svc, alice, "propose_new_chart", title="Orders", display="bar", table="orders", query=COUNT)
    assert p["focus"] is None


def test_settings_on_the_dashboard_tile_show_the_whole_dashboard(svc, store, mb, alice):
    """Set on the tile, not the chart: the chart alone would not show it."""
    mb.dashboards[4]["dashcards"][2]["visualization_settings"] = {"card.title": "Shown title"}
    two = calls(
        ("propose_change", {"chart_id": 41, "field": "name", "new_value": "Total revenue"}),
        ("propose_change", {"chart_id": 50, "field": "display", "new_value": "line"}),
    )
    out, _ = run_agent(svc, store, alice, 4, [two], "rename one, line chart for the other")
    assert out["proposal"]["kind"] == "bundle" and out["proposal"]["focus"] is None


def test_a_few_chart_changes_together_preview_just_those_charts(svc, store, mb, alice):
    two = calls(
        ("propose_change", {"chart_id": 41, "field": "name", "new_value": "Total revenue"}),
        ("propose_change", {"chart_id": 50, "field": "display", "new_value": "line"}),
    )
    out, _ = run_agent(svc, store, alice, 4, [two], "rename one, line chart for the other")
    p = out["proposal"]
    assert p["kind"] == "bundle" and [c["before"] for c in p["focus"]] == [41, 50]
    draft = {dc["card_id"] for dc in mb.dashboards[p["draft_id"]]["dashcards"] if dc.get("card_id")}
    assert all(c["after"] in draft and c["after"] not in (41, 50) for c in p["focus"])  # the draft's copies
    assert mb.cards[p["focus"][0]["after"]]["name"] == "Total revenue"


def test_dashboard_changes_show_the_whole_dashboard(svc, store, mb, alice):
    out, _ = run_agent(svc, store, alice, 4, [FOUR], "rename, line chart, payment filter and a heading")
    assert out["proposal"]["focus"] is None  # a filter and a heading change the dashboard itself
    for tool, args in (("propose_layout", {"chart_id": 41, "action": "wider"}),):
        p = build(svc, alice, tool, **args)
        assert p.get("focus") is None


def test_more_than_four_changed_charts_show_the_whole_dashboard(svc, store, mb, alice):
    for i in range(3):
        mb.cards[60 + i] = dict(mb.cards[50], id=60 + i, name=f"Chart {i}")
        mb.dashboards[4]["dashcards"].append(dict(mb.dashboards[4]["dashcards"][2], id=10 + i, card_id=60 + i,
                                                  card=mb.cards[60 + i], row=20 + 4 * i))  # fmt: skip
    five = calls(*[("propose_change", {"chart_id": c, "field": "name", "new_value": f"N{c}"}) for c in (41, 50, 60, 61, 62)])
    out, _ = run_agent(svc, store, alice, 4, [five], "rename these five")
    assert out["proposal"]["kind"] == "bundle" and out["proposal"]["focus"] is None
