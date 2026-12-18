"""A new chart type nobody named is asked about, never picked (live: "change the chart type to another chart type of
following chart: payment methods" became a pie, then a row chart)."""

from app.ai.tools.charts import type_unnamed
from tests.helpers import run_agent
from tests.test_bundle import calls
from tests.test_build import mb  # noqa: F401  (the same fake Sales dashboard 4)


class Ctx:
    def __init__(self, said, last_reply="", thread=""):
        self.said, self.last_reply, self.thread, self.last_ask = said, last_reply, thread, ""

    def heard(self):
        return f"{self.said} {self.thread}"


def test_an_unnamed_type_is_asked_about():
    vague = "can you change the chrt type to another chart type of following chart: payment methods"
    assert type_unnamed(Ctx(vague), "pie") and type_unnamed(Ctx(vague), "row")
    assert type_unnamed(Ctx("show it differently"), "line")


def test_a_named_type_or_a_picked_offer_is_fine():
    assert not type_unnamed(Ctx("make payment methods a pie chart"), "pie")
    assert not type_unnamed(Ctx("show it as horizontal bars"), "row")
    assert not type_unnamed(Ctx("make it a donut"), "pie")
    assert not type_unnamed(Ctx("turn it into a big number"), "scalar")
    offer = "Which type? 1. Pie: each method's share. 2. Horizontal bar: compare them. 3. Table: exact numbers."
    assert not type_unnamed(Ctx("yes, pie", offer), "pie")
    assert not type_unnamed(Ctx("the second one", offer), "row")
    assert not type_unnamed(Ctx("2", offer), "row")
    assert type_unnamed(Ctx("the second one", offer), "line")  # not what was offered
    assert not type_unnamed(Ctx(""), "pie")  # not from the chat


def test_the_agent_asks_instead_of_picking(svc, store, mb, alice):
    pick = calls(("propose_change", {"chart_id": 50, "field": "display", "new_value": "pie"}))
    out, model = run_agent(svc, store, alice, 4, [pick], "change the chart type of avg by city to another type")
    assert out["proposal"] is None
    err = model.results[0][0]["response"]["error"]
    assert "did not say which chart type" in err and "it is a \"bar\" chart now" in err
    out, _ = run_agent(svc, store, alice, 4, [pick], "make avg by city a pie chart")
    assert out["proposal"] and out["proposal"]["new"] == "pie"
