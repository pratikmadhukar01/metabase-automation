"""One chat message reads each thing from Metabase once (live: 177 calls to check two suggested charts)."""

import json

import pytest

from app.integrations import metabase as m


class Answer:
    status_code = 200

    def __init__(self, body):
        self.text = json.dumps(body)

    def json(self):
        return json.loads(self.text)


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def request(method, url, headers=None, **kw):
        calls.append((method, url.split("/api")[-1]))
        return Answer({"n": len(calls)})

    monkeypatch.setattr(m.requests, "request", request)
    return calls


def test_a_chart_is_read_once_per_message(sent):
    with m.read_once():
        first = m.mb("GET", "/api/card/1")
        first["n"] = "changed by the caller"
        assert m.mb("GET", "/api/card/1") == {"n": 1}
        m.mb("GET", "/api/card/2")
        m.mb("GET", "/api/card/1", params={"x": 1})
    assert len(sent) == 3
    m.mb("GET", "/api/card/1")
    m.mb("GET", "/api/card/1")  # outside a message nothing is remembered
    assert len(sent) == 5


def test_a_write_forgets_and_a_data_query_does_not(sent):
    with m.read_once():
        m.mb("GET", "/api/card/1")
        m.mb("POST", "/api/card/1/query")
        m.mb("GET", "/api/card/1")
        assert len(sent) == 2
        m.mb("PUT", "/api/card/1", json={})
        assert m.mb("GET", "/api/card/1") == {"n": 4}
        m.forget_reads()
        assert m.mb("GET", "/api/card/1") == {"n": 5}


def test_one_person_never_gets_anothers_answer(sent):
    with m.read_once():
        m.set_session("token-a", 1)
        a = m.mb("GET", "/api/card/1")
        m.set_session("token-b", 2)
        assert m.mb("GET", "/api/card/1") != a
        m.set_session(None)
