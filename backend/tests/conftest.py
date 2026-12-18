"""Shared test setup (pytest loads this file automatically).

Every test gets a brand-new app database (SQLite in a temp folder) and its own fake Metabase,
so tests never depend on each other. Nothing real is touched: no Metabase, no AI model, no Postgres
(unless you add --pg).
"""

import os

import pytest

os.environ.setdefault("METABASE_SECRET", "test-secret-test-secret-test-secret-32")

from app.ai import agent as agent_module  # noqa: E402
from app.ai import contexts  # noqa: E402
from app.ai import llm  # noqa: E402
from app.ai.tools import tables  # noqa: E402
from app.core import config  # noqa: E402  loads .env now, so each test's clean-up below always comes after it
from app.db.store import Store  # noqa: E402
from app.integrations import metabase  # noqa: E402
from app.services.access import GrantsAccess  # noqa: E402
from app.services.service import Service  # noqa: E402
from tests import fakes  # noqa: E402
from tests.sales_fixture import mb  # noqa: F401  (the fake Sales dashboard 4, for every test file)


def pytest_addoption(parser):
    parser.addoption("--pg", action="store_true", help="also run the database tests on Postgres (assistant_app_test)")


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch, tmp_path):
    """Things the app keeps in memory between calls are reset for every test."""
    # never the real app database: the app (app.main) opens a throwaway SQLite file if a test starts it. CI has no
    # real database, so a test that reached .env's one passed on a developer's PC and failed in CI.
    monkeypatch.setattr(config, "DATABASE_URL", str(tmp_path / "app.db"))
    # never the real Metabase: a test that forgot the fake (mb, sales ...) passed on a PC with Metabase running

    def no_real_metabase(*args, **kwargs):
        raise AssertionError("a test tried to reach the real Metabase; give it a fake (the mb fixture or fakes.use)")

    for name in ("request", "get", "post", "put", "delete"):
        monkeypatch.setattr(metabase.requests, name, no_real_metabase)
    contexts._cache.clear()
    tables._cache.clear()  # Metabase's answers about databases, tables and permissions
    monkeypatch.setattr(metabase, "_published_dashboards", {})
    monkeypatch.setattr(agent_module, "_agent", None)
    # the app loads .env when it starts; tests must never reach a real model, whatever the provider
    for key in (
        "LLM_MODEL",
        "LLM_MODEL_STRONG",
        "LLM_FALLBACK_MODEL",
        "LLM_TIMEOUT",
        "LLM_TEMPERATURE",
        *llm.KEYS.values(),
        "GEMINI_MODEL",
        "GEMINI_MODEL_STRONG",
        "GEMINI_FALLBACK_MODEL",
        "GEMINI_TIMEOUT",
        "CONTEXT_VERSION",
        "ADMIN_USERS",
        "USER_DAILY_BUDGET_USD",
        "APP_DAILY_BUDGET_USD",
        "MODEL_PRICES",
        "PHOENIX_URL",  # tests never send traces anywhere
        "PHOENIX_UI_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    def no_real_model(*args, **kwargs):
        raise AssertionError("a test tried to call a real AI model; give it a FakeModel or a mock_response instead")

    monkeypatch.setattr(llm.litellm, "completion", no_real_model)


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "app.db"))


@pytest.fixture
def access():
    """Who may see and change what. In the app Metabase answers; here fixed grants stand in for it."""
    return GrantsAccess()


@pytest.fixture
def svc(store, access):
    return Service(store, access)


ACCOUNTS = {  # pretend Metabase accounts: email -> (password, Metabase user id, superuser)
    "alice@example.test": ("alice-pw", 101, False),
    "bob@example.test": ("bob-pw", 102, False),
    "admin@example.test": ("admin-pw", 1, True),
}


@pytest.fixture
def metabase_accounts(monkeypatch):
    """Signing in against pretend Metabase accounts: sign_in, current_user and sign_out, with live sessions."""
    sessions: dict[str, str] = {}

    def sign_in(email, password):
        acct = ACCOUNTS.get(email.strip().lower())
        if not acct or acct[0] != password:
            raise metabase.SignInFailed("Wrong email or password.")
        token = f"tok-{len(sessions) + 1}-{email}"
        sessions[token] = email
        return token

    def current_user():
        email = sessions.get(metabase._session.get() or "")
        if email is None:
            raise metabase.SessionEnded("ended")
        _, mid, admin = ACCOUNTS[email]
        return {"metabase_user_id": mid, "email": email, "name": email.split("@")[0].title(), "is_superuser": admin,
                "personal_collection_id": 900 + mid, "group_ids": [1]}  # fmt: skip

    monkeypatch.setattr(metabase, "sign_in", sign_in)
    monkeypatch.setattr(metabase, "current_user", current_user)
    monkeypatch.setattr(metabase, "sign_out", lambda token: sessions.pop(token, None))
    return sessions


@pytest.fixture
def alice(store, access):
    """User alice (Metabase account alice@example.test, password alice-pw), may change dashboard 4."""
    uid = store.sign_in_user(101, "alice@example.test")["id"]
    access.grant(uid, 4, "Sales Overview")
    return uid


@pytest.fixture
def bob(store, access):
    """User bob (Metabase account bob@example.test, password bob-pw), may change dashboard 6."""
    uid = store.sign_in_user(102, "bob@example.test")["id"]
    access.grant(uid, 6, "Marketing Overview")
    return uid


@pytest.fixture
def sales(monkeypatch):
    """The standard fake Metabase: dashboard 4 (charts 40, 41, 42) and Bob's dashboard 6 (chart 60)."""
    return fakes.use(monkeypatch, fakes.sales_metabase())
