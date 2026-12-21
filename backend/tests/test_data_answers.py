"""Answers from data: a chart's figures read in code and said the Indian way (₹4.2L, 1.2L, 32%); the reply names only
figures it read, says the filters, and ends with its source."""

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
