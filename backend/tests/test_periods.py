"""Periods (app/core/periods.py): read from the user's words or a stored value, written back the same way."""

import pytest

from app.core import periods as P


@pytest.mark.parametrize("said, shown, stored", [
    ("only show 2017", "2017", "2017-01-01~2017-12-31"),
    ("show only the year 2018", "2018", "2018-01-01~2018-12-31"),
    ("default the last 12 months", "the last 12 months", "past12months"),
    ("past 12 months please", "the last 12 months", "past12months"),
    ("sales in the last thirty days", "the last 30 days", "past30days"),
    ("pichhle 3 mahine nahi, last 3 months", "the last 3 months", "past3months"),
    ("March 2018 only", "March 2018", "2018-03-01~2018-03-31"),
    ("for 2018-03", "March 2018", "2018-03-01~2018-03-31"),
    ("Q3 2017", "Q3 2017", "2017-07-01~2017-09-30"),
    ("2017 Q2", "Q2 2017", "2017-04-01~2017-06-30"),
    ("between 2017-01-01 and 2017-06-30", "2017-01-01 to 2017-06-30", "2017-01-01~2017-06-30"),
    ("last month", "the last month", "lastmonth"),
    ("this year", "this year", "thisyear"),
    ("today", "today", "thisday"),
])  # fmt: skip
def test_the_period_the_user_named(said, shown, stored):
    p = P.find(said)
    assert P.words(p) == shown and P.to_param(p, "date/all-options") == (stored, None)
    assert P.same(P.read(stored), p) and P.same(P.read(shown), p)  # stored and shown forms read back the same


@pytest.mark.parametrize("said", [
    "top 10 cities", "show 2000 rows", "limit to 2000 customers", "this month vs last month",
    "monthly trend since 2017", "orders before March 2018", "make it a bar chart",
])  # fmt: skip
def test_no_single_period_named(said):
    assert P.find(said) is None


def test_last_year_and_last_12_months_are_different_periods():
    """BUG-38: "the last 12 months" was saved as last year."""
    assert P.same(P.read("lastyear"), P.find("last year")) and P.same(P.read("past1years"), P.read("lastyear"))
    assert not P.same(P.read("lastyear"), P.find("the last 12 months"))
    assert not P.same(P.read("thisyear"), P.find("only 2017"))  # BUG-20


def test_each_filter_type_gets_its_own_form_or_a_clear_refusal():
    march, y2017, last30 = P.find("March 2018"), P.find("2017"), P.find("last 30 days")
    assert P.to_param(march, "date/month-year") == ("2018-03", None)
    assert P.to_param(P.find("Q3 2017"), "date/quarter-year") == ("Q3-2017", None)
    assert P.to_param(last30, "date/relative") == ("past30days", None)
    assert P.to_param(P.find("2017-05-04"), "date/single") == ("2017-05-04", None)
    assert "takes a relative period" in P.to_param(y2017, "date/relative")[1]
    assert "takes one month" in P.to_param(y2017, "date/month-year")[1]


def test_a_mismatch_names_the_asked_period():
    err = P.mismatch("default it to the last 12 months", P.read("lastyear"), lambda p: f'"{P.words(p)}"')
    assert "asked for the last 12 months" in err and "uses the last year" in err
    assert P.mismatch("default it to the last 12 months", P.read("past12months"), str) is None
    assert P.mismatch("make it red", P.read("lastyear"), str) is None  # no period named: nothing to check
