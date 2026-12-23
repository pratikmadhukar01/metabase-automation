"""Small helpers shared by the tests."""

import pytest

from app.ai.agent import Agent, Turn
from app.services.service import ServiceError


def expect(status, fn, *args, **kwargs):
    """Call fn and check it is refused with this HTTP-style status. Returns the error message."""
    with pytest.raises(ServiceError) as caught:
        fn(*args, **kwargs)
    assert caught.value.status == status, f"expected {status}, got {caught.value.status}: {caught.value.message}"
    return caught.value.message


class FakeModel:
    """A scripted stand-in for Gemini: plays its turns in order and records what it was sent."""

    def __init__(self, script, judge=None, intent=None, replies=None):
        self.script, self.system, self.history, self.declarations, self.results = list(script), None, None, None, []
        self.intent = intent  # the AI's reading of the message (app/ai/intent.py); none: the older checks decide
        self.judged = list(judge or [])  # the judge's answers, in order (app/ai/judge.py); none: no judge
        self.judge_asked = []

        self.replies = None if replies is None else list(replies)  # the AI's reading of each reply (replies.py)

    def make_reply_reads(self):
        return self.replies

    def make_intent(self):
        return self.intent

    def make_judge(self):
        if not self.judged:
            return None

        def judge(question):
            self.judge_asked.append(question)
            return self.judged.pop(0) if self.judged else None

        return judge

    def start(self, system, history, declarations=None):
        self.system, self.history, self.declarations = system, history, declarations
        return self

    def first(self):
        return self.script.pop(0)

    def send_results(self, results):
        self.results.append(results)
        nxt = self.script.pop(0) if self.script else Turn()
        if isinstance(nxt, Exception):  # a scripted failure: too slow, busy ...
            raise nxt
        return nxt

    def say(self, note):
        """The app's note asking for an answer in words; with nothing scripted left, the model says nothing."""
        self.results.append([{"name": "say", "response": {"note": note}}])
        return self.script.pop(0) if self.script else Turn()


def call(name, **args):
    """A model turn that calls one tool."""
    return Turn(calls=[{"name": name, "args": args}])


def run_agent(svc, store, user, dashboard_id, script, message="hi", version=None, intent=None, replies=None):
    """One chat turn through the real agent loop with a scripted model. Returns (result, model). `intent`: the AI's
    reading of the message (app/ai/intent.py)."""
    store.add_message(user, dashboard_id, "user", message)
    model = FakeModel(script, intent=intent, replies=replies)
    return Agent(model, version).handle(svc, user, dashboard_id, message), model
