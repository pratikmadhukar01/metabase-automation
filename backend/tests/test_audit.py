"""Fixes from the codebase audit: SQL tricks, two clicks at once, Undo scope, sessions, tools, agent rounds."""

import pytest

from app.ai import agent as agent_module
from app.ai import tools
from app.ai.agent import Agent, Turn, asks_data_change
from app.ai.tools.context import _TAB_MOVE, size_asked
from app.core import pricing
from app.integrations import metabase as m
from app.safety import sqlcheck
from app.services.service import ServiceError
from tests.helpers import FakeModel, call, expect, run_agent

OLD = "SELECT city, SUM(amount) FROM public.orders WHERE 1=1 [[AND city = {{city}}]] GROUP BY 1"
ALLOWED = {"orders", "public.orders"}  # what tables.sql_allowed gives for public.orders (public: the default schema)


# ---------------------------------------------------------------- SQL checker
@pytest.mark.parametrize(
    "sql",
    [
        # a CTE named like an allowed table that reads another table
        "WITH orders AS (SELECT * FROM payroll) SELECT * FROM orders WHERE 1=1 [[AND city = {{city}}]]",
        # an allowed table name in another schema
        "SELECT * FROM hr.orders WHERE 1=1 [[AND city = {{city}}]]",
        # MySQL runs what is inside /*! */
        "SELECT /*! SLEEP(10) */ city FROM orders WHERE 1=1 [[AND city = {{city}}]]",
        # sequences are changed by nextval
        "SELECT nextval('orders_id_seq') FROM orders WHERE 1=1 [[AND city = {{city}}]]",
    ],
)
def test_sql_tricks_are_refused(sql):
    assert sqlcheck.check(sql, OLD, ALLOWED)


def test_normal_ctes_and_the_same_schema_still_pass():
    cte = (
        "WITH t AS (SELECT city, amount FROM orders) "
        "SELECT city, SUM(amount) FROM t WHERE 1=1 [[AND city = {{city}}]] GROUP BY 1"
    )
    assert sqlcheck.check(cte, OLD, ALLOWED) is None
    assert sqlcheck.check(OLD.replace("SUM", "AVG"), OLD, ALLOWED) is None


# ---------------------------------------------------------------- two clicks at once
def test_a_proposal_is_claimed_once(svc, store, sales, alice):
    p = svc.propose(alice, 4, 41, "display", "line")
    assert store.claim(p["id"], "pending", "approving")
    assert not store.claim(p["id"], "pending", "approving")  # the second click loses
    expect(409, svc.approve, alice, p["id"])
    expect(409, svc.reject, alice, p["id"])


def test_a_failed_approve_can_be_tried_again(svc, store, sales, alice, monkeypatch):
    p = svc.propose(alice, 4, 41, "display", "line")
    real = m.update_card

    def down(*a, **k):
        raise m.MetabaseError("Metabase is down")

    monkeypatch.setattr(m, "update_card", down)
    expect(502, svc.approve, alice, p["id"])
    assert store.get_proposal(p["id"])["status"] == "pending"
    monkeypatch.setattr(m, "update_card", real)
    assert svc.approve(alice, p["id"])["status"] == "applied"
    assert sales.cards[41]["display"] == "line"


def test_a_proposal_stuck_mid_approve_is_released(svc, store, sales, alice, monkeypatch):
    from app.services import service as service_mod

    p = svc.propose(alice, 4, 41, "display", "line")
    store.claim(p["id"], "pending", "approving")  # the app stopped half-way
    svc.cleanup(ttl_minutes=60)
    assert store.get_proposal(p["id"])["status"] == "approving"  # a request may still be working on it
    monkeypatch.setattr(service_mod, "STUCK_SECONDS", -1)  # now it is old
    svc.cleanup(ttl_minutes=60)
    assert store.get_proposal(p["id"])["status"] == "pending"
    assert svc.approve(alice, p["id"])["status"] == "applied"


def test_the_newer_proposal_is_kept_when_its_preview_fails(svc, store, sales, alice, monkeypatch):
    p1 = svc.propose(alice, 4, 41, "display", "line")
    monkeypatch.setattr(m, "copy_card", lambda *a, **k: (_ for _ in ()).throw(m.MetabaseError("down")))
    with pytest.raises((m.MetabaseError, ServiceError)):
        svc.propose(alice, 4, 41, "name", "Revenue")
    assert store.get_proposal(p1["id"])["status"] == "pending"  # the older one was not thrown away


# ---------------------------------------------------------------- a draft that cannot be deleted
def test_the_change_is_saved_even_when_its_draft_cannot_be_deleted(svc, store, sales, alice, monkeypatch):
    p = svc.propose(alice, 4, 41, "display", "line")
    monkeypatch.setattr(m, "delete_card", lambda *a, **k: (_ for _ in ()).throw(m.MetabaseError("down")))
    assert svc.approve(alice, p["id"])["status"] == "applied"
    assert store.get_proposal(p["id"])["status"] == "applied"  # so Undo is still offered


# ---------------------------------------------------------------- Undo touches only what the change touched
def test_chart_undo_keeps_another_fields_later_edit(svc, sales, alice):
    p = svc.propose(alice, 4, 41, "display", "line")
    svc.approve(alice, p["id"])
    sales.cards[41]["description"] = "edited in Metabase later"
    svc.undo(alice, p["id"])
    assert sales.cards[41]["display"] == "bar"
    assert sales.cards[41]["description"] == "edited in Metabase later"


# ---------------------------------------------------------------- sessions
def test_a_session_ends_when_the_user_is_blocked_here_or_has_no_metabase_session(svc, store, metabase_accounts):
    user, token = svc.login("alice@example.test", "alice-pw")
    session = svc.session_for(user, token)
    assert svc.session_user(session)["id"] == user["id"]
    assert svc.session_user(session)["metabase_session"] == token
    assert svc.session_user({}) is None
    assert svc.session_user({"uid": user["id"]}) is None  # an old cookie without a Metabase session
    store.set_disabled(user["id"], True)
    assert svc.session_user(session) is None


# ---------------------------------------------------------------- tools
def test_a_wrong_argument_type_goes_back_to_gemini_as_an_error(svc, sales, alice):
    ctx = svc.context(alice, [4])
    out = tools.run_tool(ctx, "propose_arrange", {"dashboard_id": 4, "per_row": "two"})
    assert "error" in out


def test_guard_patterns():
    assert size_asked("two charts per row") and size_asked("put them side by side")
    assert not size_asked("rename Tab 2") and not size_asked("why is the last chart not the same size as the others?")
    assert _TAB_MOVE.search("move all charts from the second tab to the first")
    assert _TAB_MOVE.search("delete the Sales tab")
    assert not _TAB_MOVE.search("make the Sales chart say Revenue and move it to the top of the tab")


def test_the_data_note_is_only_for_real_data_changes():
    assert asks_data_change("delete all rows from the orders table")
    assert not asks_data_change("update this chart's data to show the top 5 cities")
    assert not asks_data_change("drop the region filter from the sales table chart")


def test_a_bad_model_price_is_ignored(monkeypatch):
    monkeypatch.setenv("MODEL_PRICES", '{"good": [1, 2, 0.5], "bad": [1, 2]}')
    got = pricing.prices()
    assert got["good"] == (1.0, 2.0, 0.5) and "bad" not in got


# ---------------------------------------------------------------- agent rounds and usage
def test_after_the_last_round_only_one_answer_in_words_is_asked(svc, store, sales, alice):
    """Out of rounds with nothing prepared: one more call, for the reason in words (BUG-07); its tools never run."""
    script = [call("list_charts", dashboard_id=4) for _ in range(agent_module.MAX_STEPS)]
    script.append(Turn(text="I kept looking at the charts but could not tell which one you mean. Which one?",
                       calls=[{"name": "list_charts", "args": {}}]))  # fmt: skip
    out, model = run_agent(svc, store, alice, 4, script)
    assert len(model.results) == agent_module.MAX_STEPS and "NOTE FROM THE APP" in str(model.results[-1])
    assert out["proposal"] is None and out["reply"].startswith("I kept looking")
    assert [st["tool"] for st in out["steps"]].count("list_charts") == agent_module.MAX_STEPS


def test_tokens_of_a_failed_turn_are_still_counted(svc, store, sales, alice, monkeypatch):
    class Failing(FakeModel):
        def send_results(self, results):
            raise agent_module.ModelUnavailable("busy")

    model = Failing(
        [Turn(calls=[{"name": "list_charts", "args": {"dashboard_id": 4}}], usage={"input": 100, "output": 10})]
    )
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setenv("GEMINI_MODEL", "fake")
    monkeypatch.setattr(agent_module, "_agent", Agent(model))
    store.add_message(alice, 4, "user", "hi")
    out = agent_module.handle(svc, alice, 4, "hi")
    assert out["error"] and out["usage"]["input_tokens"] == 100


def test_a_schema_and_table_quoted_as_one_name_is_refused_with_the_fix():
    """BUG-42 live re-test: FROM "kaggle.orders" passed the check, then the database said the table does not exist."""
    allowed = {"kaggle.orders", "kaggle.order_payments"}
    for sql in ('SELECT count(*) FROM "kaggle.orders"', 'SELECT count(*) FROM "public"."kaggle.orders"'):
        err = sqlcheck.check(sql, "", allowed)
        assert err and 'write kaggle.orders (or "kaggle"."orders")' in err
    assert sqlcheck.check('SELECT count(*) FROM "kaggle"."orders" o', "", allowed) is None
    assert sqlcheck.check("SELECT count(*) FROM kaggle.orders", "", allowed) is None
