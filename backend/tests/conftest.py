"""Shared test setup (pytest loads this file automatically).

Every test gets a brand-new app database (SQLite in a temp folder) and its own fake Metabase,
so tests never depend on each other. Nothing real is touched: no Metabase, no Gemini, no Postgres
(unless you add --pg).
"""

import os

import pytest

os.environ.setdefault("METABASE_SECRET", "test-secret-test-secret-test-secret-32")

from app.ai import agent as agent_module
from app.ai import contexts  # noqa: E402
from app.core import security  # noqa: E402
from app.db.store import Store  # noqa: E402
from app.integrations import metabase  # noqa: E402
from app.services.service import Service  # noqa: E402
from tests import fakes  # noqa: E402


def pytest_addoption(parser):
    parser.addoption("--pg", action="store_true", help="also run the database tests on Postgres (assistant_app_test)")


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """Things the app keeps in memory between calls are reset for every test."""
    contexts._cache.clear()
    monkeypatch.setattr(metabase, "_published_dashboards", {})
    monkeypatch.setattr(agent_module, "_agent", None)
    # the app loads .env when it starts; tests must never reach the real Gemini
    for key in (
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "GEMINI_MODEL_STRONG",
        "GEMINI_FALLBACK_MODEL",
        "CONTEXT_VERSION",
        "ADMIN_USERS",
        "USER_DAILY_BUDGET_USD",
        "APP_DAILY_BUDGET_USD",
        "MODEL_PRICES",
        "PHOENIX_URL",  # tests never send traces anywhere
        "PHOENIX_UI_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    def no_real_gemini(*args, **kwargs):
        raise AssertionError("a test tried to use the real Gemini; give it a FakeModel instead")

    monkeypatch.setattr(agent_module, "GeminiModel", no_real_gemini)


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "app.db"))


@pytest.fixture
def svc(store):
    return Service(store)


@pytest.fixture
def alice(store):
    """User alice (password alice-pw), owner of dashboard 4."""
    uid = store.create_user("alice", security.hash_password("alice-pw"))
    store.add_dashboard(uid, 4, "Sales Overview")
    return uid


@pytest.fixture
def bob(store):
    """User bob (password bob-pw), owner of dashboard 6."""
    uid = store.create_user("bob", security.hash_password("bob-pw"))
    store.add_dashboard(uid, 6, "Marketing Overview")
    return uid


@pytest.fixture
def sales(monkeypatch):
    """The standard fake Metabase: dashboard 4 (charts 40, 41, 42) and Bob's dashboard 6 (chart 60)."""
    return fakes.use(monkeypatch, fakes.sales_metabase())
