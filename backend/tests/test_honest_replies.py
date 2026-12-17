"""The user never looks for a preview that does not exist, and a "yes" builds the plan it agreed to: the code checks
both, not only the rules given to Gemini. Also: a colour the user agreed to or copied from another chart is theirs."""

import pytest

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
    assert "is not one of them" in model.results[0][1]["response"]["error"]
    assert out["proposal"] and "Not in this preview from what you said yes to: Total Revenue by Segment" in out["reply"]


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


# ---------------------------------------------------------------- BUG-62: a yes to charts offered in a chat reply
OFFER = """Based on your data, here are 3 charts you could add:

1. **Average Order Value (AOV)**: A scalar chart showing the average order amount.
2. **Top 5 Payment Modes**: A pie chart of revenue by payment mode.
3. **Monthly New Customers**: A line chart of new customer sign-ups over time.

Would you like me to add any of these?

You can also try the suggestions just above the message box."""


@pytest.mark.parametrize("said, picked", [
    ("yes, please", ["Average Order Value", "Top 5 Payment Modes", "Monthly New Customers"]),
    ("ok all of them", ["Average Order Value", "Top 5 Payment Modes", "Monthly New Customers"]),
    ("yes, 1 and 3", ["Average Order Value", "Monthly New Customers"]),
    ("add the first two", ["Average Order Value", "Top 5 Payment Modes"]),
    ("add the last one", ["Monthly New Customers"]),
    ("add 2", ["Top 5 Payment Modes"]),
    ("yes the payment modes one", ["Top 5 Payment Modes"]),
    ("no thanks", []),
    ("make the pie red", []),
])  # fmt: skip
def test_a_yes_to_offered_charts_is_a_plan_of_the_ones_picked(said, picked):
    assert plan_items(OFFER, said) == picked


def test_an_offer_is_only_a_list_that_asks_to_build():
    assert plan_items("Your top cities are:\n1. Mumbai\n2. Delhi\n", "yes") == []
    assert plan_items("Shall I add one of these?\n1. Revenue by city", "yes") == []  # one item: nothing to keep apart


def test_same_chart_other_words_is_in_the_offer_another_chart_is_not():
    offer = ["Average Order Value", "Top 5 Payment Modes", "Monthly New Customers"]
    for title in ("Average Order Value", "Payment Modes Breakdown", "New Customers by Month"):
        assert in_plan(title, offer, "yes")
    for title in ("Customers by State", "Customers by City", "Orders by Status"):
        assert not in_plan(title, offer, "yes")


def test_an_offered_chart_that_cannot_be_built_is_not_swapped_and_the_reply_says_why(svc, store, mb, alice):  # noqa: F811
    """Live (dashboard 302): "Monthly New Customers" needs a sign-up date the table lacks; "Customers by State" was
    built instead, without a word."""
    store.add_message(alice, 4, "user", "can you suggest me few more charts?")
    store.add_message(alice, 4, "assistant", OFFER)
    tries = calls(("propose_new_chart", chart("Average Order Value", "city")),
                  ("propose_new_chart", chart("Monthly New Customers", "signup_date")))  # fmt: skip
    swap = calls(("propose_new_chart", chart("Customers by State", "city")))
    out, model = run_agent(svc, store, alice, 4, [tries, swap, Turn(text="Monthly New Customers cannot be built.")],
                           "yes, please", "v3")  # fmt: skip
    errors = [str(r) for r in model.results]
    assert any("is not one of them" in e for e in errors)
    assert out["proposal"] and "Customers by State" not in out["reply"]
    assert "Not in this preview from what you said yes to:" in out["reply"]
    assert "Monthly New Customers (the data has no signup date column)" in out["reply"]
    assert "Top 5 Payment Modes" in out["reply"]  # not tried at all: still named


def test_the_same_change_sent_twice_is_in_the_preview_once(svc, store, mb, alice):  # noqa: F811
    """Live (BUG-62 run): after another chart failed, the model sent a prepared chart again; it was shown twice."""
    same = ("propose_new_chart", chart("Orders by City", "city"))
    out, _ = run_agent(svc, store, alice, 4, [calls(same), calls(same), Turn(text="ok")], "add orders by city", "v3")
    assert out["proposal"]["kind"] == "new_chart"


def test_why_not_built_names_only_the_column():
    from app.ai.agent import why_not_built

    steps = [{"args": {"title": "Review Score by Category"}, "error": "x: Unknown column "
              "'kaggle.category_names → product_category_name_english' for group by."}]  # fmt: skip
    assert why_not_built("Review Score by Category", steps) == "the data has no product category name english column"
    assert why_not_built("Orders by City", steps) == ""


def test_a_column_in_another_table_is_named_not_called_missing(svc, mb, alice):  # noqa: F811
    """Live: "Revenue by Order Status (the data has no order status column)" while the orders table has it."""
    from app.ai.agent import table_with, why_not_built

    ctx = svc.context(alice, [4])
    assert table_with(ctx, 4, "payment_mode") == "orders" and table_with(ctx, 4, "warehouse") is None
    steps = [{"args": {"title": "Revenue by mode"}, "error": "x: Unknown column 'payment_mode' for group by."}]
    assert why_not_built("Revenue by mode", steps, lambda c: table_with(ctx, 4, c)) == (
        "payment mode is in the orders table; ask me to add it from there"
    )
