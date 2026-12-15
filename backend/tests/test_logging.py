"""Log lines: the important events are logged, and secrets or chat text never are."""

import logging

from app.ai import agent as A
from app.ai.agent import Agent, Turn
from app.core.logs import FORMAT, request_id, setup_logging
from tests.helpers import FakeModel, expect


def test_failed_login_is_logged_without_the_password(svc, alice, metabase_accounts, caplog):
    caplog.set_level(logging.INFO, logger="app")
    expect(401, svc.login, "alice@example.test", "my-secret-guess")
    svc.login("alice@example.test", "alice-pw")
    assert "login failed for 'alice@example.test'" in caplog.text and "login ok" in caplog.text
    assert "my-secret-guess" not in caplog.text and "alice-pw" not in caplog.text


def test_proposal_lifecycle_is_logged(svc, sales, alice, caplog):
    caplog.set_level(logging.INFO, logger="app")
    p = svc.propose(alice, 4, 41, "display", "area")
    svc.approve(alice, p["id"])
    svc.undo(alice, p["id"])
    for event in ("proposed chart", "approved", "undone"):
        assert f"{event} proposal={p['id']} user={alice} dashboard=4" in caplog.text, event


def test_chat_turn_is_logged_without_the_message_text(svc, sales, alice, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="app")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "m")
    monkeypatch.setattr(A, "_agent", Agent(FakeModel([Turn(text="Sure.")])))
    svc.chat(alice, 4, "my private question about revenue", A)
    assert "chat turn user=" in caplog.text and "outcome=answer" in caplog.text
    assert "private question" not in caplog.text


def test_a_failed_chat_turn_is_logged_with_its_error(svc, sales, alice, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="app")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "m")

    class Boom:
        def start(self, *a):
            raise RuntimeError("quota exceeded")

    monkeypatch.setattr(A, "_agent", Agent(Boom()))
    svc.chat(alice, 4, "hi", A)
    assert "chat turn failed: RuntimeError" in caplog.text and "outcome=error" in caplog.text


def test_log_lines_carry_the_request_id(capsys):
    setup_logging("INFO")
    try:
        token = request_id.set("abc12345")
        logging.getLogger("app.test").info("hello")
        request_id.reset(token)
        line = capsys.readouterr().err.strip()
        assert "[req abc12345] app.test: hello" in line and "INFO" in line
    finally:  # back to normal, so other tests' log capture still works
        app_log = logging.getLogger("app")
        app_log.handlers, app_log.propagate = [], True
        app_log.setLevel(logging.NOTSET)
    assert "%(request_id)s" in FORMAT
