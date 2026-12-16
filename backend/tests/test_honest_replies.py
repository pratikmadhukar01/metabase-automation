"""The user never looks for a preview that does not exist, and a "yes" builds the plan it agreed to: the code checks
both, not only the rules given to Gemini. Also: a colour the user agreed to or copied from another chart is theirs."""

from app.ai.agent import Turn, honest_reply, in_plan, plan_items
from tests.helpers import run_agent
from tests.test_build import mb  # noqa: F401  (the same fake Sales dashboard 4)


def calls(*pairs):
    return Turn(calls=[{"name": n, "args": a} for n, a in pairs])


# ---------------------------------------------------------------- no preview claimed without one
def test_a_preview_claimed_without_a_proposal_is_replaced(svc, store, mb, alice):  # noqa: F811
    failing = calls(("propose_change", {"chart_id": 999, "field": "display", "new_value": "line"}))
    lie = Turn(text="I've prepared a preview of the line chart. Compare Before and After, then Approve or Reject.")
    out, _ = run_agent(svc, store, alice, 4, [failing, lie], "make it a line")
    assert out["proposal"] is None
    assert "preview" not in out["reply"].lower() and "once more" not in out["reply"]
    assert 'Which chart do you mean: "Revenue"' in out["reply"]  # BUG-07: the real question, not "say it again"


def test_honest_reply_keeps_real_answers_and_catches_claims():
    assert honest_reply("Card payments bring the most sales.", []) == "Card payments bring the most sales."
    assert honest_reply("Which colour would you like?", []) == "Which colour would you like?"
    for claim in ("I've updated the colours.", "The chart has been renamed.", "Preview ready: 2 changes"):
        assert "nothing" in honest_reply(claim, [])


# ---------------------------------------------------------------- a "yes" builds exactly the plan
PLAN = (
    "Here is my plan:\n1. Count of Customers by Segment: bar chart, customers by segment.\n"
    "2. Total Revenue by Segment: bar chart, sum of order amount by segment.\n\nShall I build it?"
)


def test_plan_items_only_when_the_user_agrees():
    assert plan_items(PLAN, "yes build it") == ["Count of Customers by Segment", "Total Revenue by Segment"]
    assert plan_items(PLAN, "no, make it by city") == []
    assert plan_items("Which charts?", "yes") == []
    assert in_plan("Customers by Segment", ["Count of Customers by Segment"], "")
    assert not in_plan("Customers by City", ["Count of Customers by Segment", "Total Revenue by Segment"], "")


def chart(title, column):
    return {"title": title, "display": "bar", "table": "orders", "query": {"metric": "count", "group_by": [column]}}


def test_a_chart_swapped_in_for_a_planned_one_is_refused(svc, store, mb, alice):  # noqa: F811
    store.add_message(alice, 4, "user", "add new charts")
    store.add_message(alice, 4, "assistant", PLAN.replace("Customers by Segment", "Orders by City"))
    swapped = calls(("propose_new_chart", chart("Orders by City", "city")),
                    ("propose_new_chart", chart("Orders by Mode", "payment_mode")))  # fmt: skip
    honest = calls(("propose_new_chart", chart("Orders by City", "city")))
    explain = Turn(text="Total Revenue by Segment needs the orders and customers together, which I cannot join.")
    out, model = run_agent(svc, store, alice, 4, [swapped, honest, explain], "yes build it", "v3")
    assert "not in it" in model.results[0][1]["response"]["error"]
    assert out["proposal"] and "Not in this preview from the plan: Total Revenue by Segment" in out["reply"]


def test_a_chart_the_user_adds_with_their_yes_is_allowed(svc, store, mb, alice):  # noqa: F811
    store.add_message(alice, 4, "user", "add a chart")
    store.add_message(alice, 4, "assistant", "Here is my plan:\n1. Orders by City: count by city\n\nShall I build it?")
    both = calls(("propose_new_chart", chart("Orders by City", "city")),
                 ("propose_new_chart", chart("Orders by Payment Mode", "payment_mode")))  # fmt: skip
    out, _ = run_agent(svc, store, alice, 4, [both], "yes, and also orders by payment mode", "v3")
    assert len(out["proposal"]["items"]) == 2 and "Not in this preview" not in out["reply"]


def test_a_reply_saying_a_preview_exists_when_none_was_made_is_replaced():
    """Reported: "I've prepared the color update for the pie chart. Take a look at the preview" with nothing made."""
    for claim in ("I've prepared the color update for the pie chart.", "Take a look at the preview and approve it!",
                  "I’ve prepared it", "The preview shows the new colours."):  # fmt: skip
        assert "nothing" in honest_reply(claim, [])
    for fine in ("Which colour should each slice get? I will then show you a preview.",
                 "Should I prepare that for you?"):  # fmt: skip
        assert honest_reply(fine, []) == fine
