"""Gemini loop for filters, using the filter fake Metabase and a scripted model. Run: python tests/test_agent_filters.py"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(__file__))
import test_filters as F  # noqa: E402
from test_agent import FakeModel, call  # noqa: E402  (this also loads the chart fake Metabase)

from app.integrations import metabase as m  # noqa: E402

m.mb = F.fake  # use the filter fake Metabase for this file
from app.ai.agent import Agent, Turn  # noqa: E402
from app.core import security  # noqa: E402
from app.db.store import Store  # noqa: E402
from app.services.service import Service  # noqa: E402

store = Store(os.path.join(tempfile.mkdtemp(), "a.db"))
svc = Service(store)
alice = store.create_user("alice", security.hash_password("x"))
store.add_dashboard(alice, 4, "Sales Overview")


def run(script, message):
    store.add_message(alice, 4, "user", message)
    model = FakeModel(script)
    return Agent(model).handle(svc, alice, 4, message), model


# list the filters, then propose: preview is a draft dashboard
out, model = run(
    [
        call("list_filters", dashboard_id=4),
        call("propose_filter", dashboard_id=4, filter_name="City", new_value="Mumbai"),
    ],
    "show only Mumbai",
)
p = out["proposal"]
assert p and p["kind"] == "filter" and p["new"] == "Mumbai" and p["draft_id"] in F.dashboards
assert F.default_of(4, "p-city") is None
assert [f["name"] for f in model.results[0][0]["response"]["filters"]] == ["City", "Date", "Min Qty"]
assert "list_filters" in model.system
print("1 list then propose a filter -> draft dashboard, live dashboard untouched")

# a bad value goes back to Gemini, which then answers in text
out, model = run(
    [
        call("propose_filter", dashboard_id=4, filter_name="City", new_value="Atlantis"),
        Turn(text="I could not find Atlantis. Try Mumbai, Delhi or Pune."),
    ],
    "show Atlantis",
)
assert out["proposal"] is None and "not a value" in model.results[0][0]["response"]["error"]
print("2 unknown value -> error returned to Gemini, no draft")

# Gemini cannot aim at another dashboard
out, model = run(
    [
        call("list_filters", dashboard_id=6),
        call("propose_filter", dashboard_id=6, filter_name="Channel", new_value="x"),
        Turn(text="I can only help with this dashboard."),
    ],
    "other",
)
assert (
    out["proposal"] is None and model.results[0][0]["response"]["dashboard_id"] == 4
)  # guessed id replaced by the open one
assert "error" in model.results[1][0]["response"]  # dashboard 6's filter is not here
print("3 other dashboard id -> the open dashboard is used; another dashboard's filter is refused")
print("\nALL AGENT FILTER TESTS PASSED")
