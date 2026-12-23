"""BUG-129 to BUG-131, found in the FEAT-8 stage B live runs on dashboard 523."""

from app.ai import intent
from app.ai.agent import Agent, Turn
from app.ai.tools import build
from app.ai.tools.context import Context
from tests.helpers import FakeModel, run_agent

BY_CITY = {"metric": "count", "group_by": [{"column": "city"}]}
BY_MODE = {"metric": "sum", "column": "amount", "group_by": [{"column": "payment_mode"}]}
PREVIEW = "I've prepared a preview. {}. Compare Before and After, then Approve or Reject."


def offer(title, query):
    return {"title": title, "display": "bar", "table": "orders", "query": query}


def judged(misnamed=(), count=None):
    """A judge answering the offer's two questions by what they ask."""

    def judge(q):
        return {"misnamed": list(misnamed)} if "misnamed" in q else {"count": count}

    return judge


def test_two_offers_showing_the_same_data_are_one(mb):
    """BUG-129 (live): "suggest 2 charts about cities" offered two charts both showing the number of orders by city."""
    ctx = Context(1, [4])
    ctx.said = "suggest 2 charts about cities"
    out = build.offer_charts(ctx, 4, [offer("Orders by City", BY_CITY), offer("City Order Count", BY_CITY)])
    assert out["can_build"] == ["Orders by City"] and len(ctx.offered) == 1
    assert "same data" in out["cannot_build"][0]["why"]


def test_a_title_that_says_other_data_is_sent_back(mb):
    """BUG-129 (live): "Orders by Customer City" counted customers. The AI reads each title against its data."""
    ctx = Context(1, [4])
    ctx.said = "suggest charts about cities and payments"
    ctx.judge = judged(misnamed=[2, 9])
    out = build.offer_charts(ctx, 4, [offer("Orders by City", BY_CITY), offer("Customers by Payment", BY_MODE)])
    assert out["can_build"] == ["Orders by City"] and [o["title"] for o in ctx.offered] == ["Orders by City"]
    assert "title does not say what it shows" in out["cannot_build"][0]["why"]


def test_fewer_offers_than_asked_are_topped_up_or_said(mb, svc, store, alice):
    """BUG-131 (live): "suggest 3 charts about payments" listed 2 without a word."""
    ctx = Context(1, [4])
    ctx.said = "suggest 3 charts about payments"
    ctx.judge = judged(count=3)
    out = build.offer_charts(ctx, 4, [offer("Revenue by Payment Mode", BY_MODE)])
    assert "asked for 3 charts" in out["note"] and "offer 2 more" in out["note"]
    ctx = Context(1, [4])
    ctx.said = "suggest charts about payments"
    ctx.judge = judged(count=None)
    assert "asked for" not in build.offer_charts(ctx, 4, [offer("Revenue by Payment Mode", BY_MODE)])["note"]


def test_why_after_rejected_previews_is_answered_from_the_record(svc, store, mb, alice):
    """BUG-130 (live): "who told you to change my pie??" after rejected previews got "I mixed up which chart"."""
    p = svc.propose(alice, 4, 41, "display", "bar", "make it a bar")
    store.add_message(alice, 4, "user", "make it a bar")
    store.add_message(alice, 4, "assistant", PREVIEW.format("Revenue: chart type line -> bar"))
    svc.reject(alice, p["id"])
    no = {k: False for k in intent.QUESTIONS}
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="I mixed up which chart.")], "who told you to change my pie??",
                       intent=dict(no, why=True))  # fmt: skip
    assert res["reply"].startswith("Your last preview (") and "changed nothing" in res["reply"]
    assert "Undo" in res["reply"] and "mixed up" not in res["reply"]
    q = svc.propose(alice, 4, 42, "display", "line", "make it a line")
    svc.approve(alice, q["id"])
    r = svc.propose(alice, 4, 41, "display", "pie", "make it a pie")
    svc.reject(alice, r["id"])
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="unused")], "why did you touch that", intent=dict(no, why=True))
    assert "The last change you approved was:" in res["reply"]


def test_top_10_and_top_5_of_the_same_list_are_one_offer(mb):
    """BUG-129 (live re-test): "Top 10 Customer Cities" and "Top 5 Customer Cities" were offered as two ideas."""
    ctx = Context(1, [4])
    ctx.said = "suggest charts about cities"
    desc, asc = {"by": "metric", "direction": "desc"}, {"by": "metric", "direction": "asc"}
    out = build.offer_charts(ctx, 4, [
        offer("Top 3 Cities by Orders", dict(BY_CITY, sort=desc, limit=3)),
        offer("Top 2 Cities by Orders", dict(BY_CITY, sort=desc, limit=2)),
        offer("Quietest 2 Cities", dict(BY_CITY, sort=asc, limit=2)),
    ])  # fmt: skip
    assert out["can_build"] == ["Top 3 Cities by Orders", "Quietest 2 Cities"]
    assert "same data" in out["cannot_build"][0]["why"]


def test_a_change_to_a_dashboard_chart_after_an_offer_takes_no_offer(svc, store, mb, alice):
    """BUG-132 (live): "make Payment Modes Share a bar chart" after an offer built the offered "Payment Value by
    Type": the pick question never said that chart is already on the dashboard."""
    look = {"table": "orders", "title": "Revenue in Pune", "query": {"metric": "sum", "column": "amount", "filters": [
        {"column": "city", "op": "=", "values": ["Pune"]}]}}  # fmt: skip
    ask = Turn(calls=[{"name": "ask_data", "args": look}])
    res, _ = run_agent(svc, store, alice, 4, [ask, Turn(text="Pune brought in ₹9.5L.")], "how much did Pune make?")
    store.add_message(alice, 4, "assistant", res["reply"])
    name, chart_id = "Monthly Revenue Trend", 41
    message = f"make {name} a line chart"
    change = Turn(calls=[{"name": "propose_change",
                          "args": {"chart_id": chart_id, "field": "display", "new_value": "line"}}])  # fmt: skip
    store.add_message(alice, 4, "user", message)
    no = {k: False for k in intent.QUESTIONS}
    model = FakeModel([change], judge=[{"picked": []}], intent=dict(no, build=True, change=True))
    out = Agent(model, None).handle(svc, alice, 4, message)
    assert out["proposal"]["field"] == "display" and out["proposal"]["new"] == "line"
    asked = model.judge_asked[0]
    assert "already on the dashboard" in asked and name in asked.split("already on the dashboard", 1)[1]
