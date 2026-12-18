"""Replies about what the data has (25-question live test, 2026-12-18)."""

from app.ai import agent

TABLES = [{"name": "kaggle.orders", "fields": [{"name": n} for n in (
    "order_id", "order_status", "order_purchase_timestamp", "order_delivered_customer_date",
    "order_estimated_delivery_date")]},
    {"name": "kaggle.order_items", "fields": [{"name": n} for n in ("order_id", "price", "freight_value")]}]  # fmt: skip


def test_saying_delivery_dates_cannot_be_seen_makes_it_look_again():
    # Q3: "I can't see the underlying order delivery dates or lateness data" without ever looking
    said = "How many orders were delivered late last year, and is it getting better or worse month by month?"
    found = agent.columns_named(TABLES, said, "I can't see the underlying order delivery dates or lateness data.")
    assert "kaggle.orders.order_delivered_customer_date" in found and "kaggle.orders.order_estimated_delivery_date" in found


def test_no_numbers_is_not_a_claim_that_data_is_missing():
    said = "Which state has the most orders?"
    assert agent.columns_named(TABLES, said, "I can't see the data itself to look up which state has most orders.") == []


def test_a_sql_offer_for_data_that_does_not_exist_is_dropped_and_the_rest_kept():
    # Q22: "no profit column ... or would you like to calculate profit using a SQL chart?"
    reply = ("The tables do not include a profit column, only price and freight value. Would you like a chart of "
             "Revenue by Product Category instead, or would you like to calculate profit using a SQL chart?")
    out = agent.impossible_sql_offer(reply, TABLES)
    assert "SQL" not in out and out.endswith("Revenue by Product Category instead?")
    ok = "The query builder cannot compute date differences. Would you like a SQL chart of delivery days?"
    assert agent.impossible_sql_offer(ok, TABLES) == ok  # possible with SQL: kept


def test_a_copied_history_line_is_sent_back_once_then_never_shown(svc, store, alice):
    # live: the reply was "[proposed: A new chart ...]" copied from the chat history, and nothing was made
    from app.ai.agent import Turn
    from tests.helpers import run_agent

    echo = Turn(text='[proposed: A new chart "X" (bar)]')
    res, model = run_agent(svc, store, alice, 4, [echo, Turn(text="Which payment mode do you mean?")],
                           "copy it but only for cash orders")  # fmt: skip
    assert res["reply"] == "Which payment mode do you mean?" and "history" in str(model.results).lower()
    res, _ = run_agent(svc, store, alice, 4, [echo, echo], "copy it but only for cash orders")
    assert "[proposed" not in res["reply"] and not res.get("proposal")
