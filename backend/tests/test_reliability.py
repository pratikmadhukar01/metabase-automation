"""When the model is busy, out of quota or slow: retries, a time limit, and a clear message. Any provider (LiteLLM's
errors); no real model is called."""

import litellm
import pytest

from app.ai import agent as A
from app.ai import llm
from app.ai.agent import Agent, ModelBusy, ModelQuota, ModelTimeout
from app.ai.llm import LLMModel, LLMSession, timeout_errors

REAL = litellm.completion  # LiteLLM's own, before the tests' guard replaces it: used with mock_response only


def busy():
    return litellm.exceptions.ServiceUnavailableError("high demand", llm_provider="gemini", model="m")


def quota():
    return litellm.exceptions.RateLimitError("quota", llm_provider="gemini", model="m")


class Calls:
    """Plays back outcomes in place of litellm.completion: an exception is raised, anything else is an answer."""

    def __init__(self, outcomes):
        self.outcomes, self.timeouts = list(outcomes), []

    def __call__(self, **kw):
        self.timeouts.append(kw["timeout"])
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return REAL(model=kw["model"], messages=kw["messages"], mock_response="ok", api_key="test")


@pytest.fixture
def slept(monkeypatch):
    waits = []
    monkeypatch.setattr(llm.time, "sleep", waits.append)
    return waits


def session(monkeypatch, outcomes, turn_seconds=45):
    calls = Calls(outcomes)
    monkeypatch.setattr(llm.litellm, "completion", calls)
    owner = LLMModel("gemini/m")
    owner.turn_seconds = turn_seconds
    return LLMSession(owner, "rules", [("user", "hi")], []), calls


def test_a_busy_model_is_retried_then_answers(monkeypatch, slept):
    s, calls = session(monkeypatch, [busy(), busy(), "ok"])
    assert s.first().text == "ok"
    assert slept == [2, 5] and len(calls.timeouts) == 3


@pytest.mark.parametrize("slow", timeout_errors(), ids=lambda c: f"{c.__module__}.{c.__name__}")
def test_a_slow_answer_is_retried(monkeypatch, slept, slow):  # every timeout kind (LiteLLM, httpx, built-in)
    err = slow("slow", llm_provider="gemini", model="m") if slow is litellm.exceptions.Timeout else slow("slow")
    s, _ = session(monkeypatch, [err, "ok"])
    s.first()
    assert slept == [2]


def test_still_busy_after_the_retries_gives_up(monkeypatch, slept):
    s, calls = session(monkeypatch, [busy(), busy(), busy(), "ok"])
    with pytest.raises(ModelBusy):
        s.first()
    assert len(calls.timeouts) == 3


def test_quota_is_not_retried(monkeypatch, slept):
    s, calls = session(monkeypatch, [quota(), "ok"])
    with pytest.raises(ModelQuota):
        s.first()
    assert slept == [] and len(calls.timeouts) == 1


def test_each_call_only_gets_the_time_that_is_left(monkeypatch, slept):
    s, calls = session(monkeypatch, ["ok"], turn_seconds=20)
    s.first()
    assert 18 < calls.timeouts[0] <= 20


def test_no_call_is_made_after_the_deadline(monkeypatch, slept):
    s, calls = session(monkeypatch, ["ok"], turn_seconds=0)
    with pytest.raises(ModelTimeout):
        s.first()
    assert calls.timeouts == []


def test_no_retry_when_there_is_not_enough_time_left(monkeypatch, slept):
    s, _ = session(monkeypatch, [busy(), "ok"], turn_seconds=11)  # waiting 2 s leaves under 10 s: no retry
    with pytest.raises(ModelBusy):
        s.first()
    assert slept == []


def test_other_errors_are_not_hidden(monkeypatch, slept):
    s, _ = session(monkeypatch, [ValueError("a bug")])
    with pytest.raises(ValueError):
        s.first()


def test_anthropic_overloaded_529_counts_as_busy():
    err = litellm.exceptions.APIError(529, "overloaded", llm_provider="anthropic", model="m")
    assert isinstance(llm.classify(err), ModelBusy)


class Failing:
    def __init__(self, error):
        self.error = error

    def start(self, *a):
        raise self.error


@pytest.mark.parametrize(
    "error, kind, words",
    [
        (ModelBusy("503"), "busy", "very busy"),
        (ModelQuota("429"), "quota", "usage limit"),
        (ModelTimeout("slow"), "timeout", "too long"),
        (busy(), "busy", "very busy"),  # a library error that got past the session is still recognised
    ],
)
def test_the_user_gets_a_clear_message_and_the_trace_keeps_the_kind(
    svc, sales, alice, store, monkeypatch, error, kind, words
):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "gemini/m")
    monkeypatch.setattr(A, "_agent", Agent(Failing(error)))
    out = svc.chat(alice, 4, "make it a line chart", A)
    assert words in out["reply"] and out["proposal"] is None
    trace = store.traces(1)[0]
    assert trace["outcome"] == "error" and trace["error"].startswith(f"{kind}:")


def test_a_call_is_never_sent_a_deadline_under_10_seconds(monkeypatch, slept):
    s, calls = session(monkeypatch, ["ok"], turn_seconds=9)  # Gemini would refuse a 9 s deadline
    with pytest.raises(ModelTimeout):
        s.first()
    assert calls.timeouts == []
    s, calls = session(monkeypatch, [busy(), "ok"], turn_seconds=14)  # 2 s wait leaves 12 s: a retry gets 10+
    assert s.first() and all(t >= 10 for t in calls.timeouts)
