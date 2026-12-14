"""When Gemini is busy, out of quota or slow: retries, a time limit, and a clear message. No real Gemini is called."""

from types import SimpleNamespace

import pytest
from google.genai import errors, types

from app.ai import agent as A
from app.ai.agent import Agent, GeminiSession, ModelBusy, ModelQuota, ModelTimeout, timeout_errors


def busy():
    return errors.ServerError(503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})


def quota():
    return errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})


OK = SimpleNamespace(usage_metadata=None, candidates=[])  # an empty but valid answer


class FakeClient:
    """Plays back a list of outcomes: an exception is raised, anything else is returned."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.timeouts = []  # the time limit (ms) each call was given
        self.models = self

    def generate_content(self, model, contents, config):
        self.timeouts.append(config.http_options.timeout)
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


@pytest.fixture
def slept(monkeypatch):
    waits = []
    monkeypatch.setattr(A.time, "sleep", waits.append)
    return waits


def session(outcomes, turn_seconds=45):
    client = FakeClient(outcomes)
    owner = SimpleNamespace(types=types, client=client, model="m", turn_seconds=turn_seconds)
    return GeminiSession(owner, "rules", [("user", "hi")], []), client


def test_busy_gemini_is_retried_then_answers(slept):
    s, client = session([busy(), busy(), OK])
    assert s.first().calls == []
    assert slept == [2, 5] and len(client.timeouts) == 3


@pytest.mark.parametrize("slow", timeout_errors(), ids=lambda c: c.__module__)
def test_a_slow_answer_is_retried(slept, slow):  # every timeout kind the library may raise (httpx2, httpx, built-in)
    s, _ = session([slow("slow"), OK])
    s.first()
    assert slept == [2]


def test_still_busy_after_the_retries_gives_up(slept):
    s, client = session([busy(), busy(), busy(), OK])
    with pytest.raises(ModelBusy):
        s.first()
    assert len(client.timeouts) == 3


def test_quota_is_not_retried(slept):
    s, client = session([quota(), OK])
    with pytest.raises(ModelQuota):
        s.first()
    assert slept == [] and len(client.timeouts) == 1


def test_each_call_only_gets_the_time_that_is_left(slept):
    s, client = session([OK], turn_seconds=20)
    s.first()
    assert 18_000 < client.timeouts[0] <= 20_000


def test_no_call_is_made_after_the_deadline(slept):
    s, client = session([OK], turn_seconds=0)
    with pytest.raises(ModelTimeout):
        s.first()
    assert client.timeouts == []


def test_no_retry_when_there_is_not_enough_time_left(slept):
    s, client = session([busy(), OK], turn_seconds=11)  # waiting 2 s leaves under 10 s: no retry
    with pytest.raises(ModelBusy):
        s.first()
    assert slept == []


def test_other_errors_are_not_hidden(slept):
    s, _ = session([ValueError("a bug")])
    with pytest.raises(ValueError):
        s.first()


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
    monkeypatch.setenv("GEMINI_MODEL", "m")
    monkeypatch.setattr(A, "_agent", Agent(Failing(error)))
    out = svc.chat(alice, 4, "make it a line chart", A)
    assert words in out["reply"] and out["proposal"] is None
    trace = store.traces(1)[0]
    assert trace["outcome"] == "error" and trace["error"].startswith(f"{kind}:")


def test_gemini_is_never_sent_a_deadline_under_its_10_second_minimum(slept):
    s, client = session([OK], turn_seconds=9)  # Gemini would refuse a 9 s deadline with 400 INVALID_ARGUMENT
    with pytest.raises(ModelTimeout):
        s.first()
    assert client.timeouts == []
    s, client = session([busy(), OK], turn_seconds=14)  # 2 s wait leaves 12 s: a retry still gets at least 10 s
    assert s.first() and all(t >= 10_000 for t in client.timeouts)
