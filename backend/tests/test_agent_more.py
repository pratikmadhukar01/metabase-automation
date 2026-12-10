"""Gemini loop for layout and duplicates (scripted model, fake Metabase). Run: python tests/test_agent_more.py"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(__file__))
import test_duplicate as D  # noqa: E402
from test_agent import FakeModel, call  # noqa: E402

from app.integrations import metabase as m  # noqa: E402

m.mb = D.fake
from app.ai.agent import Agent, Turn  # noqa: E402
from app.core import security  # noqa: E402
from app.db.store import Store  # noqa: E402
from app.services.service import Service  # noqa: E402

store = Store(os.path.join(tempfile.mkdtemp(), "a.db"))
svc = Service(store)
alice = store.create_user("alice", security.hash_password("x"))
store.add_dashboard(alice, 4, "Sales")


def run(script, message):
    store.add_message(alice, 4, "user", message)
    model = FakeModel(script)
    return Agent(model).handle(svc, alice, 4, message), model


out, _ = run([call("propose_layout", chart_id=41, action="full_width")], "make the trend full width")
assert out["proposal"]["kind"] == "layout" and "24 of 24" in out["proposal"]["new"]
out, _ = run(
    [call("propose_duplicate_chart", chart_id=41, new_title="Trend line", new_display="line")], "copy trend as a line"
)
assert out["proposal"]["kind"] == "duplicate_chart" and out["proposal"]["draft_id"] in D.dashboards
out, _ = run([call("propose_duplicate_dashboard", new_name="My copy")], "copy this dashboard")
assert (
    out["proposal"]["kind"] == "duplicate_dashboard" and D.dashboards[out["proposal"]["draft_id"]]["name"] == "My copy"
)
# Gemini cannot aim at another dashboard: the open dashboard always wins, bad ids are refused
out, model = run(
    [call("propose_layout", chart_id=60, action="remove"), Turn(text="That chart is not on this dashboard.")],
    "remove other chart",
)
assert out["proposal"] is None and "not on one of the user" in model.results[0][0]["response"]["error"]
out, model = run([call("propose_layout", chart_id=41, action="explode"), Turn(text="I cannot do that.")], "explode")
assert out["proposal"] is None and "Unknown layout action" in model.results[0][0]["response"]["error"]
print("layout, duplicate chart and duplicate dashboard proposals work through the Gemini loop; bad asks refused")
print("\nALL AGENT MORE TESTS PASSED")
