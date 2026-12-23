"""FEAT-8 stage B step 4: the AI reads what each reply says; code checks and acts on it. And faster suggestions."""

from app.ai import agent as A
from app.ai import intent, replies
from app.ai.agent import Turn
from app.ai.tools import build
from app.ai.tools.context import Context, unclear_chart
from tests.helpers import call, run_agent

NO = {k: False for k in intent.QUESTIONS}
QUIET = {**{k: [] for k in replies.SENTENCES}, **{k: False for k in replies.FACTS}}


def read_of(text, **says):
    ctx = Context(1, [4])
    ctx.reply_reads = [dict(QUIET, **says)]
    return replies.Read(ctx, "", text)


def by(*columns):
    return [{"title": f"Orders by {c}", "display": "bar", "table": "orders",
             "query": {"metric": "count", "group_by": [{"column": c}]}} for c in columns]  # fmt: skip


def test_enough_checked_ideas_end_the_turn(svc, store, mb, alice):
    offer = call("offer_charts", charts=by("city", "payment_mode"))
    res, model = run_agent(svc, store, alice, 4, [offer], "suggest 2 charts", intent=dict(NO, ideas=True, count=2))
    assert not model.results  # nothing more was asked of the AI
    assert "Here are 2 charts you could add" in res["reply"] and res["proposal"] is None


def test_spare_ideas_are_not_shown(svc, store, mb, alice):
    offer = call("offer_charts", charts=by("city", "payment_mode"))
    res, _ = run_agent(svc, store, alice, 4, [offer], "suggest a chart", intent=dict(NO, ideas=True, count=1))
    assert "Here is a chart you could add" in res["reply"] and "Orders by payment_mode" not in res["reply"]


def test_more_than_ideas_still_gets_its_answer(svc, store, mb, alice):
    script = [
        call("offer_charts", charts=by("city", "payment_mode")),
        Turn(text="The trend chart covers every month of the year so far."),
    ]
    res, _ = run_agent(svc, store, alice, 4, script, "what does the trend show? and suggest 2",
                       intent=dict(NO, count=2))  # fmt: skip
    assert "covers every month" in res["reply"] and "you could add" in res["reply"]


def test_a_claim_in_any_words_is_caught(svc, store, mb, alice):
    said = "Everything is sorted for you, have a look."
    res, _ = run_agent(svc, store, alice, 4, [Turn(text=said)], "tidy the pie", intent=dict(NO, change=True),
                       replies=[dict(QUIET, claims_change=[said])])  # fmt: skip
    assert said not in res["reply"] and "nothing was prepared" in res["reply"]


def test_words_that_only_look_like_a_claim_stay(svc, store, mb, alice):
    said = "Revenue and Orders are now live on the Overview tab already, so there is nothing to move."
    res, _ = run_agent(svc, store, alice, 4, [Turn(text=said)], "is Revenue on Overview?", intent=NO, replies=[QUIET])
    assert res["reply"] == said


def test_sentences_not_in_the_reply_are_not_trusted():
    assert read_of("Which city?", claims_change=["I built it."]).lines("claims_change") is None
    assert read_of("Fine. I built it.", claims_change=["I built it."]).lines("claims_change") == ["I built it."]


def test_only_the_ungrounded_sentence_goes():
    text = "Mumbai clearly wins here. The Revenue per City chart on this dashboard lists every city with its revenue."
    kept = A.without_results(text, None, read_of(text, names_result=["Mumbai clearly wins here."]))
    assert kept.startswith("The Revenue per City chart") and "wins" not in kept


def test_missing_data_said_in_any_words_is_checked_first(svc, store, mb, alice):
    script = [Turn(text="Nobody ever wrote the margins down."), Turn(text="There is no margin column.")]
    res, model = run_agent(svc, store, alice, 4, script, "show margins", intent=dict(NO, change=True),
                           replies=[dict(QUIET, says_no_data=True), dict(QUIET, says_no_data=True)])  # fmt: skip
    assert len(model.results) == 1 and res["reply"] == "There is no margin column."


def test_which_chart_is_asked_by_meaning(mb):
    ctx = Context(1, [4])
    ctx.said = "turn the thing into a line"  # no word the older rule knows
    ctx.intent = intent.Intent(answer=dict(NO, change=True, unnamed_chart=True))
    assert "which one" in unclear_chart(ctx, 4, 42)
    ctx.intent = intent.Intent(answer=dict(NO, change=True))
    assert unclear_chart(ctx, 4, 42) is None


def test_the_count_comes_with_the_message():
    ctx = Context(1, [4])
    ctx.judge = lambda q: (_ for _ in ()).throw(AssertionError("asked again"))
    ctx.intent = intent.Intent(answer=dict(NO, ideas=True, count=3))
    assert build._asked_count(ctx) == 3
    ctx.asked_count, ctx.intent = None, intent.Intent(answer=dict(NO, ideas=True, count=None))
    assert build._asked_count(ctx) is None


def test_stored_data_is_never_changed_and_it_is_said(svc, store, mb, alice):
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="Which chart do you mean?")], "get rid of the 2021 sales",
                       intent=dict(NO, data_change=True), replies=[QUIET])  # fmt: skip
    assert A.DATA_NOTE in res["reply"]


def test_a_sum_takes_the_column_its_title_names():
    fields = [{"name": "price", "base_type": "type/Decimal"}, {"name": "unit_price", "base_type": "type/Decimal"},
              {"name": "payment_type", "base_type": "type/Text"},
              {"name": "order_id", "base_type": "type/Integer", "semantic_type": "type/FK"}]  # fmt: skip
    t = {"fields": fields}
    assert build._named_number(t, "Unit Price by Payment Type") == "unit_price"
    assert build._named_number(t, "Average price by month") == "price"
    assert build._named_number(t, "Revenue by order id") is None
    assert build._named_number({"fields": fields + [{"name": "freight", "base_type": "type/Float"}]},
                               "Price and freight by month") is None  # fmt: skip


def test_an_offer_without_its_column_is_filled_in_one_round(mb):
    ctx = Context(1, [4])
    chart = {"title": "Amount by city", "display": "bar", "table": "orders",
             "query": {"metric": "sum", "group_by": [{"column": "city"}]}}  # fmt: skip
    assert build.offer_charts(ctx, 4, [chart])["can_build"] == ["Amount by city"]
    assert ctx.offered[0]["spec"]["query"]["column"] == "amount"  # what a "yes" builds


def test_a_bare_table_name_is_the_one_this_dashboard_uses(monkeypatch):
    mine = {"name": "kaggle.customers", "schema": "kaggle", "database_id": 1, "table_id": 2, "fields": []}
    other = {"name": "customers", "schema": "public", "database_id": 1, "table_id": 1, "fields": []}
    monkeypatch.setattr(build._tables, "table_list", lambda ctx, d: [other, mine])
    monkeypatch.setattr(build, "dashboard_table_list", lambda ctx, d: [mine])
    ctx = Context(1, [4])
    assert build._completed(ctx, 4, {"title": "x", "table": "customers"})["table"] == "kaggle.customers"
    ctx.said = "use the public customers"
    assert build._completed(ctx, 4, {"title": "x", "table": "customers"})["table"] == "customers"
