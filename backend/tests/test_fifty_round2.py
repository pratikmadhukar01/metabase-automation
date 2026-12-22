"""Fixes from the second 50-question live run on dashboard 523 (BUG-121 to BUG-128)."""

import pytest

from app.ai import numbers as N
from app.ai.agent import LOOKUP_FAILED, Turn, scrub_reply, stopped_reply
from app.ai.tools import build, data, values
from app.ai.tools.context import Context
from app.core import periods
from app.integrations import mbql
from tests.helpers import call, run_agent

AVG_BY_CITY = {"metric": "avg", "column": "amount", "group_by": [{"column": "city"}]}


def ctx_saying(said: str) -> Context:
    ctx = Context(1, [4])
    ctx.said = said
    return ctx


# ---------------------------------------------------------------- BUG-121: a named day
@pytest.mark.parametrize(
    "said, day",
    [
        ("how many orders came in on 1st jan 2026?", "2026-01-01"),
        ("orders on jan 1st, 2026", "2026-01-01"),
        ("sales on 15 March 2025", "2025-03-15"),
        ("revenue on 2nd of feb 2026", "2026-02-02"),
    ],
)
def test_a_named_day_is_that_day(said, day):
    assert periods.find(said) == {"kind": "range", "start": day, "end": day}


def test_a_month_is_still_the_whole_month():
    assert periods.find("sales in jan 2026") == {"kind": "range", "start": "2026-01-01", "end": "2026-01-31"}


def test_a_lookup_for_one_day_is_not_refused_as_the_month(mb):
    """Live: refused twice as "January 2026", then tried on the wrong table: "no data" (9 orders)."""
    ctx = ctx_saying("how many orders came in on 1st jan 2026?")
    one_day = {"metric": "count", "filters": [{"column": "created_at", "op": "=", "values": ["2026-01-01"]}]}
    assert "error" not in data.ask_data(ctx, 4, "orders", one_day, "Orders on 1 Jan 2026")
    month = {"metric": "count", "filters": [{"column": "created_at", "op": "=", "values": ["2026-01"]}]}
    assert "asked for 2026-01-01" in data.ask_data(ctx, 4, "orders", month, "Orders in Jan")["error"]


# ---------------------------------------------------------------- BUG-123: an id in the answer is data
def test_a_customer_id_stays_in_the_reply():
    charts = [{"id": 43, "name": "Revenue per City"}]
    assert scrub_reply("Customer ID 8812 spent the most, ₹9.7L.", charts) == "Customer ID 8812 spent the most, ₹9.7L."
    assert scrub_reply("Customer (ID 8812) spent the most", charts) == "Customer (ID 8812) spent the most"
    assert scrub_reply("see chart id 43", charts) == 'see "Revenue per City"'
    assert scrub_reply("chart id 99 is gone", charts) == "that chart is gone"
    assert scrub_reply("Revenue per City (id 43) shows it", charts) == "Revenue per City shows it"


# ---------------------------------------------------------------- BUG-124: comparing two groups
def test_in_means_any_of(mb):
    fields = [
        {"id": 1, "name": "city", "base_type": "type/Text"},
        {"id": 2, "name": "amount", "base_type": "type/Decimal"},
    ]
    spec = mbql.check({"metric": "sum", "column": "amount", "filters": [{"column": "city", "op": "in",
                       "values": ["Mumbai", "Delhi"]}]}, fields)  # fmt: skip
    assert spec["filters"][0]["op"] == "=" and spec["filters"][0]["values"] == ["Mumbai", "Delhi"]


def test_the_groups_the_user_names_are_always_in_the_answer():
    cols = [{"name": "city", "base_type": "type/Text", "source": "breakout"},
            {"name": "sum", "display_name": "Sum", "base_type": "type/Decimal", "source": "aggregation"}]  # fmt: skip
    rows = [[f"City{i}", 1000 * (20 - i)] for i in range(12)] + [["Pune", 10]]
    s = N.summarize(cols, rows, "city6 or pune, who made more?")
    assert [a["name"] for a in s["asked_about"]] == ["City6", "Pune"] and s["asked_about"][0]["rank"] == 7
    assert "14,000" in N.figures(s)
    assert "asked_about" not in N.summarize(cols, rows, "which city made most?")


def test_a_lookup_that_only_picks_groups_goes_to_the_chart_that_lists_them(mb):
    ctx = ctx_saying("delhi or mumbai, which has the higher average?")
    two = dict(AVG_BY_CITY, filters=[{"column": "city", "op": "=", "values": ["Delhi", "Mumbai"]}])
    out = data.ask_data(ctx, 4, "orders", two, "Average for Delhi and Mumbai")
    assert 'The chart "Avg by city"' in out["error"] and "chart_id 50" in out["error"]


def test_a_question_that_ran_out_never_asks_for_a_chart_and_a_change():
    steps = [{"tool": "ask_data", "args": {}, "error": "The sum needs a column"}]
    assert stopped_reply(steps, ran_out=True) == LOOKUP_FAILED
    slow = [{"tool": "ask_data", "args": {}, "error": data.SLOW_QUESTION}]
    assert stopped_reply(slow, ran_out=True) == data.SLOW_QUESTION


# ---------------------------------------------------------------- BUG-125: an empty dashboard
def test_an_empty_dashboard_has_no_charts(mb):
    ctx = ctx_saying("create a new empty dashboard called Test Board")
    out = build.propose_new_dashboard(ctx, 4, "Test Board", [])
    assert out["status"] == "proposal_saved"
    p = ctx.proposals[out["proposal_id"]]
    assert p["new"] == 'A new empty dashboard "Test Board" (no charts yet)' and p["new_charts"] == []
    chart = {"title": "Total Orders", "display": "scalar", "table": "orders", "query": {"metric": "count"}}
    assert "EMPTY dashboard" in build.propose_new_dashboard(ctx, 4, "Test Board", [chart])["error"]


def test_a_dashboard_not_asked_empty_still_needs_charts(mb):
    ctx = ctx_saying("create a new dashboard called Sales Board")
    assert "at least one" in build.propose_new_dashboard(ctx, 4, "Sales Board", [])["error"]


# ---------------------------------------------------------------- BUG-126: tab moves only when asked
def test_a_new_tab_alone_moves_no_charts(mb):
    ctx = ctx_saying("add a new tab called Payments")
    assert "only for a new tab" in build.propose_add_tab(ctx, 4, "Payments", [41, 42])["error"]
    assert build.propose_add_tab(ctx, 4, "Payments", [])["status"] == "proposal_saved"


def test_the_chart_moves_one_chart(mb):
    ctx = ctx_saying("move the revenue chart to a payments tab")
    err = build.propose_add_tab(ctx, 4, "Payments", [41, 42])["error"]
    assert "ONE chart" in err


def test_charts_asked_for_all_move(mb):
    ctx = ctx_saying("move the revenue charts to a new Payments tab")
    assert build.propose_add_tab(ctx, 4, "Payments", [41, 42])["status"] == "proposal_saved"


# ---------------------------------------------------------------- BUG-127: the same place, renamed
def test_a_value_under_another_name_is_the_ais_pick_from_the_real_values(mb, monkeypatch):
    """No list of names in code: the AI is shown the real values and passes user_wrote when it picks one."""
    monkeypatch.setattr(values.m, "field_values", lambda fid: (["Bengaluru", "Mumbai", "Pune"], False))
    fields = [{"id": 73, "name": "city", "base_type": "type/Text"}]
    ctx = ctx_saying("whats revenue in bangalore")
    first = {"filters": [{"column": "city", "op": "=", "values": ["Bangalore"]}]}
    err = values.match_values(first, fields, ctx)
    assert "Bengaluru, Mumbai, Pune" in err and "user_wrote" in err
    again = {"filters": [{"column": "city", "op": "=", "values": ["Bengaluru"], "user_wrote": "bangalore"}]}
    assert values.match_values(again, fields, ctx) is None and ctx.renamed == {"Bengaluru": "bangalore"}
    swap = {"filters": [{"column": "city", "op": "=", "values": ["Mumbai"]}]}
    assert "Never use" in values.match_values(swap, fields, ctx)  # no word of theirs: never swapped in
    made_up = {"filters": [{"column": "city", "op": "=", "values": ["Pune"], "user_wrote": "chennai"}]}
    assert "user's own words" in values.match_values(made_up, fields, ctx)


def test_the_answer_says_the_datas_name_and_the_users_word():
    from app.ai.agent import with_renamed

    ctx = ctx_saying("whats revenue in bangalore")
    ctx.renamed = {"Bengaluru": "Bangalore"}
    assert with_renamed("Revenue there is ₹1.6Cr.", ctx).endswith("In the data: Bengaluru (you wrote Bangalore).")
    assert with_renamed("Bengaluru made ₹1.6Cr.", ctx) == "Bengaluru made ₹1.6Cr."


# ---------------------------------------------------------------- BUG-128: a chart the dashboard already has
def test_a_chart_the_dashboard_has_is_not_built_again(svc, store, mb, alice):
    args = {"dashboard_id": 4, "title": "Average Order Value by City", "display": "line", "table": "orders",
            "query": AVG_BY_CITY}  # fmt: skip
    out, model = run_agent(svc, store, alice, 4, [call("propose_new_chart", **args), Turn(text="Avg by city shows it.")],
                           "i want to see avg amount per city as a line")  # fmt: skip
    assert out["proposal"] is None and 'the chart "Avg by city" on this dashboard already shows this' in str(
        model.results
    )


def test_another_or_a_copy_is_built(svc, store, mb, alice):
    args = {"dashboard_id": 4, "title": "Average Order Value by City (2)", "display": "line", "table": "orders",
            "query": AVG_BY_CITY}  # fmt: skip
    out, _ = run_agent(
        svc, store, alice, 4, [call("propose_new_chart", **args)], "add another avg by city chart as a line"
    )
    assert out["proposal"] and out["proposal"]["kind"] == "new_chart"


def test_a_filtered_or_top_n_chart_is_a_different_chart(mb):
    ctx = ctx_saying("chart of avg amount for the top 3 cities")
    top3 = dict(AVG_BY_CITY, sort={"by": "metric", "direction": "desc"}, limit=3)
    item = {"title": "Top 3 Cities by Avg", "display": "bar", "table": "orders", "query": top3}
    assert not isinstance(build._chart_spec(ctx, 4, item), str)


def test_an_offer_of_a_chart_the_dashboard_has_is_refused(mb):
    ctx = ctx_saying("any ideas?")
    out = build.offer_charts(ctx, 4, [{"title": "Sales by City", "display": "bar", "table": "orders",
                                       "query": AVG_BY_CITY, "explain": "Average amount by city"}])  # fmt: skip
    assert out["can_build"] == [] and "already shows this" in out["cannot_build"][0]["why"]


def test_an_empty_dashboard_is_never_a_copy(mb):
    """Live re-test: "create a new empty dashboard" went to the copy tool instead (a full copy of the charts)."""
    from app.ai.tools import duplicate

    ctx = ctx_saying("create a new empty dashboard called Test Board")
    assert "EMPTY dashboard" in duplicate.propose_duplicate_dashboard(ctx, 4, "Test Board")["error"]
    ctx = ctx_saying("make a copy of this dashboard called Test Board")
    assert duplicate.propose_duplicate_dashboard(ctx, 4, "Test Board")["status"] == "proposal_saved"


def test_a_lookup_on_a_table_without_those_places_points_to_the_dashboards_table(mb, monkeypatch):
    """BUG-124 live re-test: "mumbai or delhi, who made more?" was looked up in a table of other cities, found
    nothing, and the answer was "the data has no city information"; the dashboard's own charts read a table with them.
    """
    mb.metadata["tables"].append({"id": 10, "name": "other_orders", "fields": [
        {"id": 80, "name": "customer_city", "base_type": "type/Text"},
        {"id": 81, "name": "payment_value", "base_type": "type/Decimal"}]})  # fmt: skip
    listed = {73: (["Delhi", "Mumbai", "Pune"], False), 80: (["sao paulo", "rio de janeiro"], True)}
    monkeypatch.setattr(values.m, "field_values", lambda fid: listed.get(fid))
    monkeypatch.setattr(data.m, "run_query", lambda dq: {"cols": [], "rows": []})
    ctx = ctx_saying("mumbai or delhi, who made more?")
    q = {"metric": "sum", "column": "payment_value", "group_by": [{"column": "customer_city"}],
         "filters": [{"column": "customer_city", "op": "=", "values": ["Mumbai", "Delhi"]}]}  # fmt: skip
    err = data.ask_data(ctx, 4, "other_orders", q, "Mumbai vs Delhi")["error"]
    assert 'city values of the table "orders"' in err and '"Avg by city"' in err
    q["filters"][0]["values"] = ["Recife"]  # a place no table of the dashboard has: said to be missing as before
    err = data.ask_data(ctx, 4, "other_orders", q, "Recife")["error"]  # the AI is shown the values once
    assert "orders.city (Delhi, Mumbai, Pune)" in err and "not there" in err
    assert "error" not in data.ask_data(ctx, 4, "other_orders", q, "Recife")  # then nothing found, said as such


def test_a_lookup_naming_columns_its_table_lacks_points_to_the_dashboards_table(mb):
    """Live re-test: "revenue in bangalore" was tried 6 times on a table with no city column."""
    mb.metadata["tables"].append({"id": 10, "name": "other_orders", "fields": [
        {"id": 80, "name": "customer_city", "base_type": "type/Text"},
        {"id": 81, "name": "payment_value", "base_type": "type/Decimal"}]})  # fmt: skip
    ctx = ctx_saying("whats revenue in bangalore")
    q = {"metric": "sum", "column": "amount", "filters": [{"column": "city", "op": "=", "values": ["Bangalore"]}]}
    err = data.ask_data(ctx, 4, "other_orders", q, "Revenue in Bangalore")["error"]
    assert 'The table "orders", which this dashboard\'s charts use ("Avg by city"), has amount, city: use it.' in err


def test_nothing_found_shows_the_dashboards_own_values(mb, monkeypatch):
    mb.metadata["tables"].append({"id": 10, "name": "other_orders", "fields": [
        {"id": 80, "name": "customer_city", "base_type": "type/Text"},
        {"id": 81, "name": "payment_value", "base_type": "type/Decimal"}]})  # fmt: skip
    listed = {73: (["Bengaluru", "Mumbai"], False), 80: (["sao paulo"], True)}
    monkeypatch.setattr(values.m, "field_values", lambda fid: listed.get(fid))
    monkeypatch.setattr(data.m, "run_query", lambda dq: {"cols": [], "rows": []})
    ctx = ctx_saying("whats revenue in bangalore")
    q = {"metric": "sum", "column": "payment_value",
         "filters": [{"column": "customer_city", "op": "=", "values": ["bangalore"]}]}  # fmt: skip
    err = data.ask_data(ctx, 4, "other_orders", q, "Bangalore")["error"]
    assert "orders.city (Bengaluru, Mumbai)" in err and "user_wrote" in err  # the AI decides; no names in code


def test_an_earlier_move_in_the_chat_does_not_make_a_new_tab_take_charts(svc, store, mb, alice):
    store.add_message(alice, 4, "user", "move the revenue chart to a payments tab")
    store.add_message(alice, 4, "assistant", "I've prepared a preview.")
    res, model = run_agent(svc, store, alice, 4, [
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Payments", "chart_ids": [41, 42], "keep_original": True}}]),
        Turn(calls=[{"name": "propose_add_tab", "args": {"name": "Payments", "chart_ids": []}}]),
    ], "add a new tab called Payments")  # fmt: skip
    assert "only for a new tab" in model.results[0][0]["response"]["error"]
    assert res["proposal"]["kind"] == "dashboard_edit"


def test_an_amount_nothing_read_is_never_said_whatever_the_wording():
    """Live re-test: "whats revenue in bangalore" was answered "₹85.6L" with no lookup at all."""
    from app.ai.agent import needs_data

    ctx = ctx_saying("whats revenue in bangalore")
    assert needs_data(ctx.said, "Bengaluru's total revenue is ₹85.6L.", ctx)
    assert needs_data("bangalore revenue pls", "It is ₹85.6L.", ctx)
    assert not needs_data("make it 2 per row", "Done: 2 per row.", ctx)


def test_a_gap_in_one_row_never_rearranges_every_chart(mb):
    from app.ai.tools import layout

    ctx = ctx_saying("second row has a gap on the left, pls fix")
    assert "close_gap" in layout.propose_arrange(ctx, 4, per_row=2, height=6)["error"]
    ctx = ctx_saying("there are gaps everywhere, put all charts 2 per row")
    assert "error" not in layout.propose_arrange(ctx, 4, per_row=2, height=6)


def test_a_new_dashboard_is_never_a_new_tab(mb):
    ctx = ctx_saying("create a new empty dashboard called Test Board")
    assert "new DASHBOARD" in build.propose_add_tab(ctx, 4, "Test Board", [])["error"]
    ctx = ctx_saying("add a new tab to this dashboard called Payments")
    assert build.propose_add_tab(ctx, 4, "Payments", [])["status"] == "proposal_saved"


@pytest.mark.parametrize("money", [True, False])
def test_money_asked_is_never_answered_with_a_count(mb, money):
    """Money or a count is the AI's judgement of the user's words (no word list): its "money" refuses a count."""
    ctx = ctx_saying("mumbai or delhi, who made more?")
    asked: list[str] = []
    ctx.judge = lambda q: asked.append(q) or {"money": money}
    q = {"metric": "count", "group_by": [{"column": "city"}], "filters": [{"column": "payment_mode", "op": "=",
         "values": ["UPI"]}]}  # fmt: skip
    out = data.ask_data(ctx, 4, "orders", q, "Orders by city")
    assert ("asked about money" in out.get("error", "")) is money and "who made more?" in asked[0]
    ctx.judge = None
    assert "error" not in data.ask_data(ctx, 4, "orders", q, "Orders by city")  # no judge: not guessed


def test_check_data_maps_the_users_words_to_real_columns_by_the_ais_judgement(mb):
    """No word lists: "revenue" is the amount column because the AI says so; a column that does not exist is dropped."""
    ctx = ctx_saying("can you show revenue and profit margin by city?")
    asked: list[str] = []
    ctx.judge = lambda q: asked.append(q) or {
        "found": {"revenue": ["orders.amount", "orders.made_up"], "city": ["orders.city"]},
        "missing": ["profit margin"]}  # fmt: skip
    out = build.check_data(ctx, 4, ["revenue", "city", "profit margin"])
    assert (
        out["found"]["revenue"] == ["orders: amount (orders.amount)"]
        and "orders: city (orders.city)" in out["found"]["city"]
    )
    assert (
        out["missing"] == ["profit margin"] and "orders: id [number], city [text]" in asked[0]
    )  # it saw the real columns
    ctx.judge = lambda q: {"found": {"revenue": ["orders.nope"]}}
    assert build.check_data(ctx, 4, ["revenue"])["missing"] == ["revenue"]  # an invented column is never "found"


def test_a_value_the_user_never_typed_needs_their_word(mb, monkeypatch):
    """Live re-test: "sales in bombay last month?" was answered for Mumbai without saying so: the AI used Mumbai
    straight away. A value the user did not type is used only with user_wrote, and the answer then says both."""
    monkeypatch.setattr(values.m, "field_values", lambda fid: (["Card", "Mumbai", "UPI"], False))
    fields = [{"id": 73, "name": "city", "base_type": "type/Text"}]
    ctx = ctx_saying("sales in bombay last month?")
    silent = {"filters": [{"column": "city", "op": "=", "values": ["Mumbai"]}]}
    assert 'did not write "Mumbai"' in values.match_values(silent, fields, ctx)
    shown = {"filters": [{"column": "city", "op": "=", "values": ["Mumbai"], "user_wrote": "bombay"}]}
    assert values.match_values(shown, fields, ctx) is None and ctx.renamed == {"Mumbai": "bombay"}
    typed = ctx_saying("only credit card orders in mumbai")
    both = {"filters": [{"column": "city", "op": "=", "values": ["Card", "mumbai"]}]}
    assert values.match_values(both, fields, typed) is None and both["filters"][0]["values"] == ["Card", "Mumbai"]


def test_the_tool_asks_the_judge_which_real_value_the_user_meant(mb, monkeypatch):
    """No extra round of the whole chat (live: timeouts): the tool asks the judge, keeps only a real value and the
    user's own words, and the answer shows both. A judge's different place is never taken."""
    monkeypatch.setattr(values.m, "field_values", lambda fid: (["Bengaluru", "Mumbai", "Pune"], False))
    fields = [{"id": 73, "name": "city", "base_type": "type/Text"}]
    ctx = ctx_saying("orders from banglore this year")
    ctx.judge = lambda q: {"value": "Bengaluru", "user_wrote": "banglore"}
    spec = {"filters": [{"column": "city", "op": "=", "values": ["banglore"]}]}
    assert values.match_values(spec, fields, ctx) is None and spec["filters"][0]["values"] == ["Bengaluru"]
    assert ctx.renamed == {"Bengaluru": "banglore"}
    ctx = ctx_saying("orders from kolkata")
    ctx.judge = lambda q: {"value": "Delhi", "user_wrote": "kolkata"}  # not a value of the data
    assert "not a city" in values.match_values({"filters": [{"column": "city", "op": "=", "values": ["Kolkata"]}]},
                                               fields, ctx)  # fmt: skip
    ctx = ctx_saying("orders from kolkata")
    ctx.judge = lambda q: {"value": "Pune", "user_wrote": "calcutta"}  # words the user never wrote
    assert "not a city" in values.match_values({"filters": [{"column": "city", "op": "=", "values": ["Kolkata"]}]},
                                               fields, ctx)  # fmt: skip


def test_a_value_the_user_did_not_type_is_judged_in_the_tool(mb, monkeypatch):
    monkeypatch.setattr(values.m, "field_values", lambda fid: (["Mumbai", "Pune"], False))
    fields = [{"id": 73, "name": "city", "base_type": "type/Text"}]
    ctx = ctx_saying("sales in bombay last month?")
    ctx.judge = lambda q: {"user_wrote": "bombay"}
    spec = {"filters": [{"column": "city", "op": "=", "values": ["Mumbai"]}]}
    assert values.match_values(spec, fields, ctx) is None and ctx.renamed == {"Mumbai": "bombay"}
    ctx = ctx_saying("sales last month?")
    ctx.judge = lambda q: {"user_wrote": None}  # they never asked for a city
    assert 'did not write "Pune"' in values.match_values(
        {"filters": [{"column": "city", "op": "=", "values": ["Pune"]}]}, fields, ctx)  # fmt: skip
