"""Answers from data: a chart's figures read in code and said the Indian way (₹4.2L, 1.2L, 32%); the reply names only
figures it read, says the filters, and ends with its source."""

import json

import pytest

from app.ai import numbers as N
from app.ai.agent import Turn
from app.ai.tools import data
from app.ai.tools.context import Context
from tests.helpers import run_agent

CITY = {"name": "city", "display_name": "City", "base_type": "type/Text", "source": "breakout"}
SUM = {"name": "sum", "display_name": "Sum of Amount", "base_type": "type/Float", "source": "aggregation"}
MONTH = {"name": "created_at", "display_name": "Created At: Month", "base_type": "type/DateTime", "unit": "month",
         "source": "breakout"}  # fmt: skip
COUNT = {"name": "count", "display_name": "Count", "base_type": "type/BigInteger", "source": "aggregation"}


@pytest.mark.parametrize("value, money, said", [
    (420000, True, "₹4.2L"), (13000000, True, "₹1.3Cr"), (85400, True, "₹85,400"), (100000, True, "₹1L"),
    (120000, False, "1.2L"), (1234, False, "1,234"), (4.27, False, "4.3"), (-230000, True, "-₹2.3L"),
    (12345678, False, "1.2Cr"), (154.2, True, "₹154"),
])  # fmt: skip
def test_numbers_are_said_the_indian_way(value, money, said):
    assert N.short(value, money) == said


def test_a_ranking_has_total_top_and_shares():
    s = N.summarize([CITY, SUM], [["Mumbai", 420000], ["Delhi", 290000], ["Pune", 150000], ["Bengaluru", 90000]])
    assert s["kind"] == "ranking" and s["total"] == "₹9.5L"
    assert s["top"][0] == {"name": "Mumbai", "value": "₹4.2L", "share": "44%"}


def test_an_average_has_no_total_or_share():
    avg = dict(SUM, display_name="Average of Amount")
    s = N.summarize([CITY, avg], [["Mumbai", 1540.5], ["Delhi", 1210.0]])
    assert "total" not in s and "share" not in s["top"][0] and s["top"][0]["value"] == "₹1,540"


def test_a_trend_has_latest_change_and_peak():
    rows = [["2018-08-01T00:00:00Z", 1200], ["2018-09-01T00:00:00Z", 1500], ["2018-10-01T00:00:00Z", 980]]
    s = N.summarize([MONTH, COUNT], rows)
    assert s["kind"] == "over time" and (s["from"], s["to"]) == ("Aug 2018", "Oct 2018")
    assert s["change_from_previous"] == "-35%" and s["highest"] == {"period": "Sep 2018", "value": "1,500"}


def test_a_number_tile_and_an_empty_result():
    assert N.summarize([COUNT], [[270000]]) == {"measure": "Count", "rows": 1, "kind": "number", "value": "2.7L"}
    assert N.summarize([CITY, SUM], [])["kind"] == "empty"


def test_only_figures_that_were_read_may_be_named():
    read = {"₹4.2L", "44%", "₹9.5L"}
    said = "Mumbai leads with ₹4.2 lakh, 44 percent of ₹9.5L. The top 3 cities in 2018. Pune made ₹1.7L."
    assert N.unread_figures(said, read, "which city earns most?") == ["₹1.7L"]
    assert N.unread_figures("Revenue was 4.2L (44%).", read) == []  # with or without ₹


def _ranking_chart(mb, default=None):
    mb.cards[50]["result_metadata"] = [{"name": "city"}, {"name": "revenue"}]
    param = mb.dashboards[4]["parameters"][0]
    if default is not None:
        param["default"] = default
    mb.dashboards[4]["dashcards"][2]["parameter_mappings"] = [
        {"parameter_id": "pcity", "card_id": 50, "target": ["dimension", ["field", 73, None]]}]  # fmt: skip


def test_the_chart_is_read_with_the_dashboards_filters(mb):
    _ranking_chart(mb, ["Pune"])
    ctx = Context(1, [4])
    out = data.get_chart_data(ctx, 50)
    assert out["filters_used"] == ["City = Pune"] and out["summary"]["top"] == [{"name": "Pune", "value": "₹1.5L"}]
    assert ctx.sources == ["Avg by city (City = Pune)"] and "₹1.5L" in ctx.figures


def test_overall_reads_all_the_data_and_says_which_filters_were_left_out(mb):
    _ranking_chart(mb, ["Pune"])
    out = data.get_chart_data(Context(1, [4]), 50, filters="none")
    assert out["filters_used"] == "none: all the data" and out["dashboard_filters_not_used"] == ["City = Pune"]
    assert out["summary"]["top"][0] == {"name": "Mumbai", "value": "₹4.2L", "share": "44%"}


def test_no_data_with_the_filters_gives_the_whole_picture_and_says_so(mb):
    _ranking_chart(mb, ["Chennai"])
    out = data.get_chart_data(Context(1, [4]), 50)
    assert out["no_data_with"] == ["City = Chennai"] and out["summary"]["kind"] == "ranking"
    assert "no data with the dashboard's filters" in out["how_to_answer"]


def test_a_slow_chart_says_so_and_another_dashboards_chart_is_refused(mb):
    _ranking_chart(mb)
    mb.slow = True
    assert data.get_chart_data(Context(1, [4]), 50) == {"error": data.SLOW}
    assert "not on one of the user's dashboards" in data.get_chart_data(Context(1, [4]), 999)["error"]


def _read(chart=50, filters="dashboard"):
    return Turn(calls=[{"name": "get_chart_data", "args": {"chart_id": chart, "filters": filters}}])


def test_an_answer_from_data_names_its_figures_and_its_source(svc, store, mb, alice):
    _ranking_chart(mb)
    good = Turn(text="Mumbai brings in the most: ₹4.2L, 44% of ₹9.5L. Delhi is next with ₹2.9L.")
    res, _ = run_agent(svc, store, alice, 4, [_read(), good], "which city gives us the most money?")
    assert res["reply"].startswith("Mumbai brings in the most: ₹4.2L") and res["proposal"] is None
    assert res["reply"].endswith("From: Avg by city")


def test_a_figure_it_did_not_read_is_sent_back_then_dropped(svc, store, mb, alice):
    _ranking_chart(mb)
    made_up = Turn(text="Mumbai leads with ₹4.2L. Revenue grew 18% this year.")
    res, model = run_agent(svc, store, alice, 4, [_read(), made_up, made_up], "which city earns the most?")
    assert "figures_unread" in str(res["steps"])
    assert "18%" not in res["reply"] and res["reply"].startswith("Mumbai leads with ₹4.2L.")


def test_a_data_question_answered_without_reading_is_sent_back(svc, store, mb, alice):
    _ranking_chart(mb)
    cant = Turn(text="I can't see the numbers behind the charts, but the Avg by city chart shows it.")
    good = Turn(text="Mumbai is highest with ₹4.2L (44%).")
    res, _ = run_agent(svc, store, alice, 4, [cant, _read(), good], "which city gives us the most money?")
    assert "numbers_unseen" in str(res["steps"]) and res["reply"].startswith("Mumbai is highest with ₹4.2L")


def test_overall_is_said_and_a_slow_chart_reaches_the_user_plainly(svc, store, mb, alice):
    _ranking_chart(mb, ["Pune"])
    mb.slow = True
    res, _ = run_agent(svc, store, alice, 4, [_read(), Turn(text="")], "how much revenue overall?")
    assert data.SLOW in res["reply"] or "taking too long" in res["reply"]


def test_no_chart_answers_it_offers_one(svc, store, mb, alice):
    offer = Turn(text="No chart on this dashboard shows refunds. Would you like me to add one?")
    res, _ = run_agent(svc, store, alice, 4, [offer], "how many refunds did we have last month?")
    assert res["reply"] == offer.text and "From:" not in res["reply"]


def test_a_period_not_over_yet_is_marked_and_last_finished_is_given(monkeypatch):
    """Live (21 Dec 2026): "compare revenue last month with the month before" compared December (not over) with
    November."""
    from datetime import date

    class Today(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 21)

    monkeypatch.setattr(N, "date", Today)
    rows = [["2026-10-01T00:00:00Z", 600000], ["2026-11-01T00:00:00Z", 505000], ["2026-12-01T00:00:00Z", 147000]]
    s = N.summarize([MONTH, dict(SUM, display_name="Revenue")], rows)
    assert s["latest_not_over"].startswith("Dec 2026") and s["last_finished"] == {"period": "Nov 2026", "value": "₹5L"}
    assert s["before_last_finished"]["period"] == "Oct 2026" and s["change_last_finished"] == "-16%"
    assert not N.in_progress("2018-10-01T00:00:00Z", "month", date(2026, 12, 21))


# ---------------------------------------------------------------- part B: questions no chart answers
def _ask(query, title="Revenue in Pune", table="orders"):
    return Turn(
        calls=[{"name": "ask_data", "args": {"dashboard_id": 4, "table": table, "query": query, "title": title}}]
    )


PUNE = {"metric": "sum", "column": "amount", "filters": [{"column": "city", "op": "=", "values": ["Pune"]}]}


def test_a_question_no_chart_answers_is_looked_up_and_nothing_is_saved(mb):
    ctx = Context(1, [4])
    ctx.said = "how much revenue did Pune make?"
    out = data.ask_data(ctx, 4, "orders", PUNE, "Revenue in Pune")
    assert out["summary"]["kind"] == "number" and out["summary"]["value"] == "₹9.5L"
    assert mb.datasets and not mb.writes and not mb.created  # run once, saved nowhere
    assert ctx.offered[0]["spec"]["query"] == PUNE and ctx.offered[0]["display"] == "scalar"
    assert ctx.sources[0].startswith("a quick look at the data")


def test_a_value_not_in_the_data_is_refused_like_a_new_chart(mb, monkeypatch):
    from app.ai.tools import values

    monkeypatch.setattr(values.m, "field_values", lambda fid: (["Mumbai", "Pune"], False))
    ctx = Context(1, [4])
    ctx.said = "revenue in Chennai?"
    bad = dict(PUNE, filters=[{"column": "city", "op": "=", "values": ["Chennai"]}])
    assert '"Chennai" is not a city' in data.ask_data(ctx, 4, "orders", bad, "Revenue in Chennai")["error"]
    assert not mb.datasets


def test_an_answer_no_chart_shows_names_its_figures_and_offers_the_chart(svc, store, mb, alice):
    good = Turn(text="Pune brought in ₹9.5L in revenue.")
    res, _ = run_agent(svc, store, alice, 4, [_ask(PUNE), good], "how much revenue did Pune make?")
    reply = res["reply"]
    assert reply.startswith("Pune brought in ₹9.5L") and "From: a quick look at the data" in reply
    assert reply.index("From:") < reply.index("**Revenue in Pune**") and reply.rstrip().endswith("?")
    assert res["proposal"] is None and not mb.created


def test_a_yes_after_the_answer_builds_exactly_that_chart(svc, store, mb, alice):
    first, _ = run_agent(svc, store, alice, 4, [_ask(PUNE), Turn(text="Pune brought in ₹9.5L in revenue.")],
                         "how much revenue did Pune make?")  # fmt: skip
    store.add_message(alice, 4, "assistant", first["reply"])  # as the app saves it
    res, _ = run_agent(svc, store, alice, 4, [Turn(text="unused")], "yes please")
    assert res["proposal"]["kind"] == "new_chart" and "Revenue in Pune" in res["proposal"]["new"]


def test_only_the_lookup_the_answer_uses_is_named_and_offered(svc, store, mb, alice):
    """Live: looked up without Pune, then with it: both were in "From:" and the chart offered had no Pune filter."""
    everywhere = {"metric": "sum", "column": "amount"}
    good = Turn(text="Pune brought in ₹9.5L in revenue.")
    res, _ = run_agent(svc, store, alice, 4, [_ask(everywhere, title="Revenue Pune"), _ask(PUNE, title="Revenue Pune"), good],
                       "how much revenue did Pune make?")  # fmt: skip
    reply = res["reply"]
    assert reply.count("From:") == 1 and "From: a quick look at the data (not saved as a chart)" in reply
    assert "city is Pune" in reply.split("From:")[1] and svc.offered_specs(alice, 4)[0]["query"] == PUNE


def test_a_lookup_the_answer_does_not_use_is_not_offered(svc, store, mb, alice):
    unused = {"metric": "count"}
    res, _ = run_agent(svc, store, alice, 4, [_ask(unused, title="All Orders"), _ask(PUNE), Turn(text="Pune brought in ₹9.5L.")],
                       "how much revenue did Pune make?")  # fmt: skip
    assert "All Orders" not in res["reply"] and "**Revenue in Pune**" in res["reply"]


def test_the_models_own_source_line_is_replaced_by_the_apps(svc, store, mb, alice):
    """Live: "From: Cancelled Orders This Month" written by the model, so the app's line was skipped."""
    own = Turn(text="Pune brought in ₹9.5L in revenue.\n\nFrom: Revenue In Pune (Sum, where city is Pune)")
    res, _ = run_agent(svc, store, alice, 4, [_ask(PUNE), own], "how much revenue did Pune make?")
    assert res["reply"].count("From:") == 1 and "Revenue In Pune (Sum" not in res["reply"]
    assert "From: a quick look at the data" in res["reply"]


def test_a_source_line_with_nothing_read_is_dropped(svc, store, mb, alice):
    made_up = Turn(text="I can add a chart for that.\n\nFrom: Revenue per City")
    res, _ = run_agent(svc, store, alice, 4, [made_up], "can you add a chart of revenue by city?")
    assert "From:" not in res["reply"]


def test_last_one_month_reads_last_month():
    from app.integrations import mbql

    assert (
        mbql._filter_words({"column": "Created At", "op": "last", "values": [1], "unit": "month"})
        == "Created At is last month"
    )
    assert mbql._filter_words({"column": "Created At", "op": "last", "values": [3], "unit": "month"}).endswith(
        "last 3 months"
    )


def test_last_with_no_number_means_the_last_one():
    """Live: "last month" sent as op last with no number: refused five times before it got through."""
    from app.integrations import mbql

    f = [
        {"id": 1, "name": "created_at", "base_type": "type/DateTime"},
        {"id": 2, "name": "amount", "base_type": "type/Decimal"},
    ]
    s = mbql.check(
        {"metric": "sum", "column": "amount", "filters": [{"column": "created_at", "op": "last", "unit": "month"}]}, f
    )
    assert s["filters"][0]["values"] == [1]


def test_an_answer_found_on_the_last_round_keeps_its_source_and_offer(svc, store, mb, alice, monkeypatch):
    from app.ai import agent as A

    monkeypatch.setattr(A, "MAX_STEPS", 2)
    res, _ = run_agent(svc, store, alice, 4, [_ask(PUNE), _ask(PUNE), Turn(text="Pune brought in ₹9.5L in revenue.")],
                       "how much revenue did Pune make?")  # fmt: skip
    assert "From: a quick look" in res["reply"] and "**Revenue in Pune**" in res["reply"]


def test_a_period_with_no_data_says_how_far_the_data_goes(mb, monkeypatch):
    """Live: "how much did Mumbai make last week?" -> "₹0": the data ended on 9 Dec."""
    sent = []

    def run(dq):
        sent.append(dq)
        if len(sent) == 1:
            return {"cols": [dict(SUM, display_name="Sum of Amount")], "rows": [[None]]}
        return {"cols": [{"name": "max", "base_type": "type/DateTime"}], "rows": [["2026-12-09T18:20:00Z"]]}

    monkeypatch.setattr(data.m, "run_query", run)
    ctx = Context(1, [4])
    ctx.said = "how much did Pune make last week?"
    week = dict(PUNE, filters=PUNE["filters"] + [{"column": "created_at", "op": "last", "unit": "week", "values": [1]}])
    out = data.ask_data(ctx, 4, "orders", week, "Revenue in Pune Last Week")
    assert out["summary"]["data_goes_to"] == "9 Dec 2026"
    assert 'never "₹0"' in out["how_to_answer"] and len(sent) == 2
    assert "time-interval" not in json.dumps(sent[1]) and "Pune" in json.dumps(sent[1])  # same question, no period


def test_no_data_without_a_period_asks_nothing_more(mb, monkeypatch):
    sent = []
    monkeypatch.setattr(data.m, "run_query", lambda dq: sent.append(dq) or {"cols": [SUM], "rows": []})
    ctx = Context(1, [4])
    ctx.said = "how much did Pune make?"
    out = data.ask_data(ctx, 4, "orders", PUNE, "Revenue in Pune")
    assert out["summary"]["kind"] == "empty" and "Nothing matches" in out["how_to_answer"] and len(sent) == 1


def test_an_amount_said_with_nothing_read_is_sent_back(svc, store, mb, alice):
    """Live: "how much did Mumbai make last week?" -> "Mumbai made ₹0 last week." with nothing read."""
    made_up = Turn(text="Mumbai made ₹0 last week.")
    good = Turn(text="Pune brought in ₹9.5L in revenue.")
    res, _ = run_agent(svc, store, alice, 4, [made_up, _ask(PUNE), good], "how much did Pune make last week?")
    assert "numbers_unseen" in str(res["steps"]) and "₹0" not in res["reply"]


def test_a_data_question_never_builds_the_last_offer(svc, store, mb, alice):
    """Live: after "would you like me to add it?", "how much did Mumbai make last week?" tried to build Pune's chart."""
    args = {"dashboard_id": 4, "title": "Revenue in Pune", "display": "scalar", "table": "orders", "query": PUNE}
    build = Turn(calls=[{"name": "propose_new_chart", "args": args}])
    res, _ = run_agent(
        svc, store, alice, 4, [build, _ask(PUNE), Turn(text="Pune brought in ₹9.5L.")], "how much did Pune make?"
    )
    assert res["proposal"] is None and not mb.created
    assert "question about the data" in str(res["steps"][0].get("error"))


@pytest.mark.parametrize(
    "said, data_only",
    [
        ("how much did Mumbai make last week?", True),
        ("how many orders got cancelled in Hyderabad?", True),
        ("which city gives us the most money?", True),
        ("how many orders per month? add a chart for it", False),
        ("make a chart of revenue by city", False),
        ("show revenue by city as a bar chart", False),
        ("move the total revenue chart to the top", False),
    ],
)
def test_asks_data_only(said, data_only):
    from app.ai.agent import asks_data_only

    assert asks_data_only(said) is data_only


def test_amounts_need_data_but_earlier_answers_may_be_repeated():
    assert N.unread_amounts("Mumbai made ₹0 last week.") == ["₹0"]
    assert N.unread_amounts("Up from ₹50.5L, 24% of it.", before="It made ₹50.5L (24%).") == []
    assert N.unread_amounts("Put it in the top 3 charts, 4 columns wide.") == []


@pytest.mark.parametrize("said", ["yes add it", "add it", "ok, add that please", "yes please add them"])
def test_add_it_with_nothing_offered_asks_what_to_add(said):
    """Live: "yes add it" after an answer with no offer built older offers again."""
    from app.ai.agent import context_reply

    assert context_reply(said, "Our total revenue is ₹9.6Cr.\n\nFrom: Total Revenue", [], [], []).startswith(
        "Which chart"
    )
    offered = "Here is a chart you could add:\n\n1. **Revenue in Pune**: ...\n\nWould you like me to add it?"
    assert context_reply(said, offered, [], [], []) is None


def test_a_lookup_a_dashboard_chart_already_shows_goes_to_that_chart(mb, monkeypatch):
    """Live: "which city gives us the most money?" was looked up while "Revenue per City" shows it."""
    from app.changes import query as query_changes
    from app.integrations import mbql

    by_city = {"metric": "sum", "column": "amount", "group_by": [{"column": "city"}], "filters": []}
    ctx = Context(1, [4])
    ctx.said = "which city gives us the most money?"
    orders = next(t for t in mb.metadata["tables"] if t["name"] == "orders")["id"]
    first = mb.dashboards[4]["dashcards"][0]["card_id"]
    name = mb.cards[first]["name"]
    monkeypatch.setattr(mbql, "table_of", lambda c: orders if c.get("id") == first else None)
    monkeypatch.setattr(query_changes, "read", lambda c: by_city if c.get("id") == first else None)
    top = dict(by_city, sort={"by": "metric", "direction": "desc"}, limit=1)
    out = data.ask_data(ctx, 4, "orders", top, "Top City")
    assert name in out["error"] and f"chart_id {first}" in out["error"] and not mb.datasets
    other = data.ask_data(
        ctx, 4, "orders", dict(top, filters=[{"column": "payment_mode", "op": "=", "values": ["UPI"]}]), "UPI"
    )
    assert "error" not in other  # a different question is looked up


def test_a_period_with_no_data_gives_no_figure_and_no_offer(mb, monkeypatch):
    rows = iter(
        [
            {"cols": [SUM], "rows": [[None]]},
            {"cols": [{"name": "max", "base_type": "type/DateTime"}], "rows": [["2026-12-09"]]},
        ]
    )
    monkeypatch.setattr(data.m, "run_query", lambda dq: next(rows))
    ctx = Context(1, [4])
    ctx.said = "how much did Pune make last week?"
    week = dict(PUNE, filters=PUNE["filters"] + [{"column": "created_at", "op": "last", "unit": "week", "values": [1]}])
    out = data.ask_data(ctx, 4, "orders", week, "Revenue in Pune Last Week")
    assert out["summary"] == {"kind": "nothing in this period", "data_goes_to": "9 Dec 2026"} and not ctx.offered
