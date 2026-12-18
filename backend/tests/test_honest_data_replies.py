"""Replies about what the data has (25-question live test, 2026-12-18)."""

from app.ai import agent


def test_saying_data_is_missing_is_checked_first():
    # Q3: "I can't see the underlying order delivery dates or lateness data" without ever looking (now check_data)
    assert agent.says_no_data("I can't see the underlying order delivery dates or lateness data.")
    assert agent.says_no_data("The tables do not include a profit column, only price and freight value.")


def test_no_numbers_is_not_a_claim_that_data_is_missing():
    assert not agent.says_no_data("I can't see the data itself to look up which state has most orders.")
    assert not agent.says_no_data("Your data access does not allow this calculation.")


def test_a_copied_history_line_is_sent_back_once_then_never_shown(svc, store, mb, alice):
    # live: the reply was "[proposed: A new chart ...]" copied from the chat history, and nothing was made
    from app.ai.agent import Turn
    from tests.helpers import run_agent

    echo = Turn(text='[proposed: A new chart "X" (bar)]')
    res, model = run_agent(svc, store, alice, 4, [echo, Turn(text="Which payment mode do you mean?")],
                           "copy it but only for cash orders")  # fmt: skip
    assert res["reply"] == "Which payment mode do you mean?" and "history" in str(model.results).lower()
    res, _ = run_agent(svc, store, alice, 4, [echo, echo], "copy it but only for cash orders")
    assert "[proposed" not in res["reply"] and not res.get("proposal")
