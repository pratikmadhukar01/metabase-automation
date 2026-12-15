"""Cost controls and usage metrics: price per request, budgets, thumbs, prompt versions, model routing."""

import pytest

from app.ai import agent as A
from app.ai import contexts
from app.ai.agent import Agent, ModelBusy, Turn
from app.core import pricing
from app.services.service import ServiceError
from tests.helpers import FakeModel
from tests.test_build import mb  # noqa: F401  (a fake dashboard 4 with tables, for ideas)

USAGE = {"input": 10_000, "output": 1_000, "cached": 4_000}


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setattr(A, "_other_agents", {})

    def answer(*turns):
        monkeypatch.setattr(A, "_agent", Agent(FakeModel(list(turns))))

    return answer


def say(svc, alice, text="hello", reply="Hi"):
    return svc.chat(alice, 4, text, A)


# ---------------------------------------------------------------- price per request
def test_cost_of_one_request_bills_cached_tokens_cheaper(monkeypatch):
    # 6,000 new input x $0.30 + 4,000 cached x $0.03 + 1,000 output x $2.50, per million
    assert pricing.cost_usd("gemini-3.5-flash-lite", 10_000, 1_000, 4_000) == pytest.approx(0.00442)
    assert pricing.cost_usd("unknown-model", 10, 1, 0) is None
    monkeypatch.setenv("MODEL_PRICES", '{"unknown-model": [1, 2, 0.1]}')
    assert pricing.cost_usd("unknown-model", 1_000_000, 0, 0) == pytest.approx(1.0)
    monkeypatch.setenv("MODEL_PRICES", "not json")
    assert pricing.cost_usd("unknown-model", 10, 1, 0) is None  # a bad setting is ignored, never a crash


def test_every_chat_saves_its_cost_prompt_version_and_route(svc, store, sales, alice, gemini):
    gemini(Turn(text="Hi", usage=USAGE))
    out = say(svc, alice)
    t = store.traces(1)[0]
    assert out["trace_id"] == t["id"] and t["kind"] == "chat" and t["route"] == "default"
    assert t["cost_usd"] == pytest.approx(0.00442)
    assert t["prompt_version"] == contexts.prompt_version(contexts.current())


def test_prompt_version_changes_when_the_rules_change(monkeypatch):
    before = contexts.prompt_version("v3")
    assert before.startswith("v3@") and before == contexts.prompt_version("v3")
    monkeypatch.setattr(contexts, "V3_RULES", contexts.V3_RULES + " Be brief.")
    assert contexts.prompt_version("v3") != before
    assert contexts.prompt_version("v1").startswith("v1@") and contexts.prompt_version("v2").startswith("v2@")


# ---------------------------------------------------------------- budgets
def test_a_user_over_their_daily_budget_is_stopped_before_gemini_is_called(
    svc, store, sales, alice, gemini, monkeypatch
):
    gemini(Turn(text="Hi", usage=USAGE))
    say(svc, alice)  # costs $0.00442
    monkeypatch.setenv("USER_DAILY_BUDGET_USD", "0.004")
    gemini()  # an empty script: any Gemini call would fail the test
    with pytest.raises(ServiceError) as e:
        say(svc, alice, "again")
    assert e.value.status == 429 and "budget ($0.004)" in e.value.message
    assert len(store.traces(10)) == 1 and store.messages(alice, 4)[-1]["content"] == "Hi"  # nothing saved for it

    monkeypatch.setenv("USER_DAILY_BUDGET_USD", "0")  # 0 = no limit for users ...
    monkeypatch.setenv("APP_DAILY_BUDGET_USD", "0.001")  # ... but the whole app has spent its day
    with pytest.raises(ServiceError) as e:
        say(svc, alice, "again")
    assert e.value.status == 429 and "spending limit" in e.value.message


def test_ideas_count_toward_the_budget_and_leave_a_priced_trace(svc, store, mb, alice, gemini, monkeypatch):
    model = FakeModel(
        [
            Turn(
                calls=[{"name": "give_ideas", "args": {"ideas": [{"title": "T", "why": "w", "prompt": "p"}]}}],
                usage=USAGE,
            )
        ]
    )
    model.model = "gemini-3.5-flash-lite"
    svc.make_ideas(alice, 4, model)
    t = store.traces(1)[0]
    assert t["kind"] == "ideas" and t["outcome"] == "ideas" and t["prompt_version"].startswith("ideas@")
    assert t["cost_usd"] == pytest.approx(0.00442)
    monkeypatch.setenv("USER_DAILY_BUDGET_USD", "0.001")
    gemini()
    with pytest.raises(ServiceError) as e:
        say(svc, alice)
    assert e.value.status == 429


# ---------------------------------------------------------------- thumbs
def test_thumbs_on_your_own_replies_only(svc, store, sales, alice, gemini):
    gemini(Turn(text="Hi", usage=USAGE))
    tid = say(svc, alice)["trace_id"]
    svc.feedback(alice, tid, -1, "  It changed the wrong chart  ")
    t = store.traces(1)[0]
    assert (t["feedback"], t["feedback_note"]) == (-1, "It changed the wrong chart")
    svc.feedback(alice, tid, 1, "ignored for a thumbs up")
    t = store.traces(1)[0]
    assert (t["feedback"], t["feedback_note"]) == (1, None)
    svc.feedback(alice, tid, 0, None)
    assert store.traces(1)[0]["feedback"] is None
    other = store.sign_in_user(105, "eve@example.test")["id"]
    with pytest.raises(ServiceError) as e:
        svc.feedback(other, tid, 1, None)
    assert e.value.status == 404
    with pytest.raises(ServiceError):
        svc.feedback(alice, tid, 5, None)


# ---------------------------------------------------------------- usage metrics
def test_metrics_for_admins_compare_prompt_versions_models_days_and_users(
    svc, store, sales, alice, gemini, monkeypatch
):
    gemini(Turn(text="Hi", usage=USAGE), Turn(text="Hello", usage={"input": 2_000, "output": 100, "cached": 0}))
    t1 = say(svc, alice)["trace_id"]
    say(svc, alice, "hi again")
    svc.feedback(alice, t1, -1, "too slow")
    store.save_trace(
        alice, 4, "old", "r", [], "answer", model="gemini-3.5-flash-lite", usage={"input_tokens": 1_000_000}
    )
    user = store.get_user(alice)

    with pytest.raises(ServiceError) as e:
        svc.metrics(user)
    assert e.value.status == 403
    monkeypatch.setenv("ADMIN_USERS", "bob@example.test, Alice@example.test")
    m = svc.metrics(user, days=7)
    T = m["total"]
    assert T["chats"] == 3 and T["thumbs_down"] == 1 and T["good_pct"] == 0.0
    assert T["cost_usd"] == pytest.approx(0.00442 + 0.00085 + 0.30, abs=1e-4)  # the old one is priced from its tokens
    assert T["cache_hit_pct"] == round(100 * 4_000 / 1_012_000, 1)
    assert [r["key"] for r in m["by_user"]] == ["alice@example.test"] and len(m["by_day"]) == 1
    assert {r["key"] for r in m["by_model"]} == {
        "gemini/gemini-3.5-flash-lite (default)"
    }  # old and new traces: one row
    assert contexts.prompt_version(contexts.current()) in {r["key"] for r in m["by_prompt_version"]}
    assert m["bad_replies"][0]["note"] == "too slow" and m["today"]["user_budget_usd"] == 0.5


# ---------------------------------------------------------------- model routing
def test_big_requests_go_to_the_strong_model_only_when_one_is_set(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "cheap")
    assert A.pick_model("Build a new dashboard for sales", None) == ("gemini/cheap", "default")  # no strong model
    monkeypatch.setenv("GEMINI_MODEL_STRONG", "strong")
    assert A.pick_model("Build a new dashboard for sales", None) == ("gemini/strong", "strong")
    assert A.pick_model("yes", "Here is my plan:\n1. ...") == ("gemini/strong", "strong")  # building an agreed plan
    assert A.pick_model("Rename A to B, make C a bar, add a heading and connect the city filter", None)[1] == "strong"
    assert A.pick_model("Make Total Revenue a bar chart", None) == ("gemini/cheap", "default")
    assert A.pick_model("Set the city filter to Pune", "I've prepared a preview.") == ("gemini/cheap", "default")


def test_a_busy_model_falls_back_once(svc, store, sales, alice, gemini, monkeypatch):
    class Busy:
        def start(self, *a):
            raise ModelBusy("503 overloaded")

    monkeypatch.setattr(A, "_agent", Agent(Busy()))
    assert "busy" in say(svc, alice)["reply"]  # no fallback model set: the plain message
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "backup-model")
    A._other_agents["gemini/backup-model"] = Agent(FakeModel([Turn(text="Hi from the backup", usage=USAGE)]))
    assert say(svc, alice)["reply"] == "Hi from the backup"
    t = store.traces(1)[0]
    assert (t["model"], t["route"]) == ("gemini/backup-model", "fallback") and t[
        "cost_usd"
    ] is None  # no price set for it


def test_flash_is_priced_and_its_announced_price_change_applies_from_its_date():
    from datetime import datetime, timezone

    dec = datetime(2026, 12, 31, 12, tzinfo=timezone.utc).timestamp()
    jan = datetime(2027, 1, 1, 0, 1, tzinfo=timezone.utc).timestamp()
    assert pricing.cost_usd("gemini-3.6-flash", 1_000_000, 0, 0, at=dec) == pytest.approx(0.75)
    assert pricing.cost_usd("gemini-3.6-flash", 1_000_000, 1_000_000, 1_000_000, at=jan) == pytest.approx(0.15 + 7.50)
    assert pricing.cost_usd("gemini-3.5-flash-lite", 1_000_000, 0, 0, at=jan) == pytest.approx(0.30)  # no change


def test_a_price_in_env_wins_over_the_dated_ones(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setenv("MODEL_PRICES", '{"gemini-3.6-flash": [1, 1, 1]}')
    jan = datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp()
    assert pricing.cost_usd("gemini-3.6-flash", 1_000_000, 0, 0, at=jan) == pytest.approx(1.0)
