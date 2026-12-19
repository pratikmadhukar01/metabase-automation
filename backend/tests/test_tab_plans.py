"""Live (dashboard 282, 2026-12-18): "Suggest how to group these charts into 2 or 3 tabs" was answered with a good
tab plan three times, and the app replaced it each time: a list of the dashboard's own charts was taken for an
unchecked offer of new charts (the AI then made up charts), "Shall I set up these tabs?" was taken for a claim
that a change was made, and an offer replaced the whole reply. Also: "Orders by Day of Week" over a per-day
chart, and "Count of rows by created at" in the offer."""

from app.ai import agent as A
from app.ai import plain
from app.ai.agent import Turn
from app.ai.tools.build import date_part_error, plain_words
from tests.helpers import run_agent

NAMES = ["Count by City", "Customers by Segment", "Customers by City", "Monthly Total Revenue", "Order Count by Status"]
INLINE = """Here is a plan to group your charts into 3 tabs:

1. **Customers**: Count by City, Customers by Segment, Customers by City
2. **Sales & Revenue**: Monthly Total Revenue
3. **Orders & Operations**: Order Count by Status

Shall I build it? You can also tell me what to change."""
BULLETS = """Here is my suggested grouping of the charts into 2 tabs:

1. **Customers** (Customer insights)
   - Count by City (1106)
   - Customers by Segment (1110)

2. **Orders & Revenue**
   - Monthly Total Revenue (3006)
   - Order Count by Status (3106)

Shall I set up these tabs? You can also tell me what to change."""
NEW = """Here are 2 charts you could add:

1. **Revenue by City**: total revenue per city (bar chart).
2. **Count by City (2017)**: orders per city in 2017.

Would you like me to add them?"""


def test_a_tab_plan_of_the_dashboards_charts_is_no_offer_of_new_charts():
    for plan in (INLINE, BULLETS):
        assert A.offered_items(plan, NAMES) == [] and not A.unchecked_offer(plan, [], NAMES)
        assert A.plan_items(plan, "yes", NAMES) == []  # a yes never builds "Customers" as a chart
    # new charts are still offers, even one named like a chart on the dashboard (a copy for a tab)
    assert A.offered_items(NEW, NAMES) == ["Revenue by City", "Count by City"] and A.unchecked_offer(NEW, [], NAMES)


def test_a_tab_plan_reply_is_kept_whole(svc, store, mb, alice):
    plan = (
        "Here is a plan to group your charts into 2 tabs:\n\n1. **Revenue**: Revenue, Revenue (no variable)\n"
        "2. **Cities**: Avg by city\n\nShall I build it? You can also tell me what to change."
    )  # dashboard 4's
    res, model = run_agent(svc, store, alice, 4, [Turn(text=plan)], "Suggest how to group these charts into 2 tabs")
    assert (
        "2. **Cities**: Avg by city" in res["reply"] and model.results == [] and "check_offer" not in str(res["steps"])
    )


def test_a_question_is_not_a_claim_of_a_change():
    for asked in ("Shall I set up these tabs?", "Should I put them side by side?", "Once I set up the tabs, ok?"):
        assert not A._CLAIMS_CHANGE.search(asked)
    for claim in ("I set up the tabs.", "I put the charts on two tabs.", "I've built the new dashboard."):
        assert A._CLAIMS_CHANGE.search(claim)
    assert A.honest_reply(BULLETS, []) == BULLETS


def test_an_offer_keeps_the_rest_of_the_answer():
    offered = [{"title": "Orders by Weekday", "display": "bar", "explain": "Orders per day of the week"}]
    steps = [{"tool": "offer_charts", "args": {"charts": [{"title": "Orders by Weekday"}, {"title": "AOV"}]}}]
    answer = "Your busiest month was March, with 1,240 orders."
    listed = "1. **Orders by Weekday**: orders per weekday.\n2. **AOV**: refused.\n\nWould you like me to offer these?"
    out = A.with_offer(f"{answer}\n\nHere are 2 charts you could add:\n\n{listed}", offered, steps)
    assert out.startswith(answer) and out.endswith(A.offer_reply(offered)) and "AOV" not in out
    assert A.with_offer("Here you go.", offered, steps) == A.offer_reply(offered)


def test_a_title_naming_a_date_part_needs_that_grouping():
    per_day = {"group_by": [{"column": "created_at", "unit": "day"}]}
    assert "day-of-week" in date_part_error("Orders by Day of Week", per_day)
    assert "hour-of-day" in date_part_error("Busiest Hour of the Day", {"group_by": [{"column": "t", "unit": "hour"}]})
    assert date_part_error("Orders by Weekday", {"group_by": [{"column": "created_at", "unit": "day-of-week"}]}) is None
    assert date_part_error("Orders by Day", per_day) is None


def test_offers_say_what_is_counted_in_business_words():
    table = {"name": "orders", "display_name": "Orders"}
    said = plain_words("Count of rows by created_at (weekday)", table)
    assert said.startswith("Number of orders by") and "rows" not in said and "created_at" not in said
    assert plain.say("Count of rows by city", {}) == "Number of records by city"


def test_the_reader_is_you_not_the_analyst():
    """BUG-90 (live): "The analyst recently rejected adding this chart ... three times"."""
    assert (
        A.to_you('The analyst recently rejected adding "X" three times.')
        == 'You recently rejected adding "X" three times.'
    )
    assert (
        A.to_you("I see the user has asked twice; it is the analyst's call.")
        == "I see you have asked twice; it is your call."
    )
    assert A.to_you("Filter by the user id.") == "Filter by the user id."


def test_a_rejection_never_stops_what_the_user_asks_for_now(svc, store, mb, alice):
    """BUG-91 (live): "Add a bar chart of orders by hour of the day" got "this chart was also recently rejected"."""
    refusal = Turn(text='Adding this chart ("Orders by Hour of Day") was also recently rejected. Is there another one?')
    built = Turn(text="Here you go.")
    res, model = run_agent(svc, store, alice, 4, [refusal, built], "Add a bar chart of orders by hour of the day")
    assert "build_asked" in str(res["steps"]) and "recently rejected" not in res["reply"]
    assert any("asking for this NOW" in str(r) for r in model.results)
    assert A.refuses_for_a_rejection("Could you please add it back?", "You rejected it earlier.")
    assert not A.refuses_for_a_rejection("Why didn't you add it?", "You rejected it earlier, so I left it out.")
    assert not A.refuses_for_a_rejection("Add a pie of sales by city", "Which city field should I use?")


def test_app_notes_and_other_people_are_not_in_the_reply():
    said = plain.say(
        "As noted in recent changes, that chart was rejected by you or someone else, so I left it out.", {}
    )
    assert said == "That chart was rejected by you, so I left it out."
    for said, plain_said in (
        (
            "Because the recent changes showed that chart had been rejected, I asked.",
            "Because that chart had been rejected, I asked.",
        ),
        ("I saw in the recent activity that this chart had been rejected.", "I saw that this chart had been rejected."),
        ("I noticed in our recent history that you had rejected it.", "I noticed that you had rejected it."),
    ):
        assert plain.say(said, {}) == plain_said
