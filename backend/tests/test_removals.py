"""Taking many (or all) charts off a dashboard asks "are you sure?" in the chat first, enforced in code."""

from app.ai.agent import Turn
from app.changes import removals
from app.services.service import public
from tests.helpers import run_agent
from tests.test_build import mb  # noqa: F401  (the same fake Sales dashboard 4: charts 41, 42 and 50)


def remove(*ids, extra=()):
    return Turn(
        calls=[{"name": "propose_layout", "args": {"chart_id": c, "action": "remove"}} for c in ids] + list(extra)
    )


def chat(svc, store, alice, message, turn):
    """One chat turn, saved like the real chat does (the assistant's reply is part of the history)."""
    out, _ = run_agent(svc, store, alice, 4, [turn], message)
    store.add_message(alice, 4, "assistant", out["reply"])
    return out


def charts_on(mb):
    return sorted(dc["card_id"] for dc in mb.dashboards[4]["dashcards"] if dc.get("card_id"))


def test_removing_every_chart_asks_first_and_yes_builds_a_red_warned_preview(svc, store, mb, alice):
    drafts = len(mb.dashboards)
    first = chat(svc, store, alice, "remove all charts", remove(41, 42, 50))
    assert first["proposal"] is None and first["reply"].startswith(removals.QUESTION_START)
    assert "3 charts" in first["reply"] and "no charts" in first["reply"] and "Undo" in first["reply"]
    assert len(mb.dashboards) == drafts and charts_on(mb) == [41, 42, 50]  # nothing built, nothing changed

    p = chat(svc, store, alice, "yes", remove(41, 42, 50))["proposal"]
    shown = public(p)
    assert shown["removes"] == 3 and shown["warnings"][0].startswith("Removes 3 charts")
    svc.approve(alice, p["id"])
    assert charts_on(mb) == []
    svc.undo(alice, p["id"])
    assert charts_on(mb) == [41, 42, 50]


def test_a_small_removal_goes_straight_to_a_warned_preview(svc, store, mb, alice):
    out = chat(svc, store, alice, "remove the payment chart", remove(42))
    assert out["proposal"] and public(out["proposal"])["removes"] == 1
    assert public(out["proposal"])["warnings"][0].startswith("Removes 1 chart")


def test_no_means_no_and_a_later_request_asks_again(svc, store, mb, alice):
    chat(svc, store, alice, "remove all charts", remove(41, 42, 50))
    chat(svc, store, alice, "no, keep them", Turn(text="Okay, I left them as they are."))
    again = chat(svc, store, alice, "remove all charts", remove(41, 42, 50))
    assert again["proposal"] is None and again["reply"].startswith(removals.QUESTION_START)


def test_yes_cannot_be_stretched_to_more_charts_or_a_late_answer(svc, store, mb, alice, monkeypatch):
    chat(svc, store, alice, "remove three charts", remove(41, 42, 50))
    fewer = chat(svc, store, alice, "yes but keep 50", remove(41, 42))  # fewer than asked about: fine
    assert fewer["proposal"] is not None

    store.add_message(alice, 4, "user", "now remove all of them")
    chat(svc, store, alice, "remove all", remove(41, 42, 50))
    monkeypatch.setattr(removals, "CONFIRM_SECONDS", -1)  # the yes came too late
    late = chat(svc, store, alice, "yes", remove(41, 42, 50))
    assert late["proposal"] is None and late["reply"].startswith(removals.QUESTION_START)


def test_removals_inside_a_bundle_are_counted_too(svc, store, mb, alice):
    rename = {"name": "propose_change", "args": {"chart_id": 41, "field": "name", "new_value": "Sales total"}}
    small = chat(svc, store, alice, "rename and drop two", remove(42, 50, extra=[rename]))["proposal"]
    assert small["kind"] == "bundle" and public(small)["warnings"][0].startswith("Removes 2 charts")
    big = chat(svc, store, alice, "rename and drop everything", remove(41, 42, 50, extra=[rename]))
    assert big["proposal"] is None and big["reply"].startswith(removals.QUESTION_START)


def test_what_counts_as_big():
    on = {1, 2, 3, 4}
    assert not removals.is_big({1: "a", 2: "b"}, on)
    assert removals.is_big({1: "a", 2: "b", 3: "c"}, on)  # 3 or more
    assert removals.is_big({1: "a"}, {1})  # the last chart on the dashboard
    assert not removals.is_big({}, set())
