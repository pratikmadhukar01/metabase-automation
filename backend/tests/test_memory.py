"""Dashboard memory and user memory: rules said with "from now on", rules learned from approved changes (twice),
taken back on Undo, applied in code to new charts and layouts, one line for the AI, the Preferences list."""

import pytest

from app.ai import contexts
from app.ai.agent import Agent, Turn
from app.integrations import mbql
from app.services import memory
from tests import fakes
from tests.helpers import FakeModel, expect

FIELDS = [
    {"id": 72, "name": "id", "base_type": "type/Integer"},
    {"id": 73, "name": "city", "base_type": "type/Text"},
    {"id": 74, "name": "payment_mode", "base_type": "type/Text"},
    {"id": 75, "name": "amount", "base_type": "type/Decimal"},
]
COUNT = {"metric": "count", "group_by": ["city"]}
RED = "#EF8C8C"


def bar(cid, name, colour=None):
    q = mbql.build(mbql.check({"metric": "sum", "column": "amount", "group_by": ["city"]}, FIELDS), 9, 2, FIELDS)
    viz = {"series_settings": {"sum": {"color": colour}}} if colour else {}
    return fakes.card(cid, name, "bar", dataset_query=q, visualization_settings=viz)


@pytest.fixture
def mb(monkeypatch):
    cards = {50: bar(50, "A"), 51: bar(51, "B"), 52: bar(52, "C"), 53: bar(53, "D"), 60: bar(60, "Red 1", RED),
             61: bar(61, "Red 2", RED)}  # fmt: skip
    dashboards = {
        4: {"id": 4, "name": "Sales", "collection_id": 5, "parameters": [],  # four charts in a row, 6 wide
            "dashcards": [fakes.dashcard(i, cid, 0, (i - 1) * 6, 6, 5) for i, cid in ((1, 50), (2, 51), (3, 52), (4, 53))]},
        6: {"id": 6, "name": "Reds", "collection_id": 5, "parameters": [],  # two red bars, half width
            "dashcards": [fakes.dashcard(7, 60, 0, 0, 12, 6), fakes.dashcard(8, 61, 0, 12, 12, 6)]},
        8: {"id": 8, "name": "Empty", "collection_id": 5, "parameters": [], "dashcards": []},
    }  # fmt: skip
    metadata = {"tables": [{"id": 9, "name": "orders", "fields": FIELDS}]}
    return fakes.use(monkeypatch, fakes.FakeMetabase(cards, dashboards, metadata=metadata))


@pytest.fixture
def alice(store, access):
    uid = store.sign_in_user(101, "alice@example.test")["id"]
    for did in (4, 6, 8):
        access.grant(uid, did, f"Dashboard {did}")
    return uid


@pytest.fixture
def viewer(store, access):
    uid = store.sign_in_user(103, "viewer@example.test")["id"]
    access.grant(uid, 4, "Sales", level="read")
    return uid


def new_bar(svc, user, did, title="Orders by city"):
    return svc.propose_tool(user, did, "propose_new_chart",
                            {"title": title, "display": "bar", "table": "orders", "query": COUNT}, "test")  # fmt: skip


def placed(mb, did, card_id):
    return mb.place(did, card_id)


def arrange(svc, user, did, per_row, said="test"):
    return svc.propose_tool(user, did, "propose_arrange", {"per_row": per_row}, said)


# ---------------------------------------------------------------- what "from now on" words mean
@pytest.mark.parametrize("said, want", [
    ("from now on put 3 charts per row", [("per_row", 3)]),
    ("always use four charts in a row", [("per_row", 4)]),
    ("from now on make bar charts red", [("color.bar", "red")]),
    ("always use blue for charts", [("color.any", "blue")]),
    ("going forward, new charts half width", [("chart_width", 12)]),
    ("from now on only use bar charts", [("note.from_now_on_only_use_bar_charts", "from now on only use bar charts")]),
    ("always colour alternate rows red", [("note.always_colour_alternate_rows_red", "always colour alternate rows red")]),
    ("why is this chart always zero?", []),
    ("make bar charts red", []),
])  # fmt: skip
def test_rules_in_the_users_words(said, want):
    assert memory.rules_said(said) == want


def test_scope_mine_or_the_dashboards():
    assert memory.scope_said("from now on 3 charts per row", can_edit=True) == "dashboard"
    assert memory.scope_said("from now on 3 charts per row on all my dashboards", can_edit=True) == "user"
    assert memory.scope_said("from now on 3 charts per row", can_edit=False) == "user"  # a viewer's rule is theirs


# ---------------------------------------------------------------- learned from approved changes, taken back on Undo
def test_twice_the_same_way_becomes_a_rule_and_undo_takes_it_back(svc, store, mb, alice):
    first = arrange(svc, alice, 4, 2)
    svc.approve(alice, first["id"])
    rows = store.preferences("dashboard", 4)
    assert [(r["key"], r["value"], r["seen"]) for r in rows] == [("per_row", 2, 1)] and not memory.in_force(rows[0])
    assert memory.rules(store, alice, 4) == {}  # seen once: still being learned
    mb.dashboards[4]["dashcards"][0]["size_x"] = 5  # someone changes it again; the same request a second time
    second = arrange(svc, alice, 4, 2)
    svc.approve(alice, second["id"])
    found = memory.rules(store, alice, 4)
    assert found["per_row"]["value"] == 2 and found["per_row"]["scope"] == "dashboard"
    assert memory.in_force(store.preferences("user", alice)[0])  # and the user's habit
    svc.undo(alice, second["id"])
    assert memory.rules(store, alice, 4) == {} and store.preferences("dashboard", 4)[0]["seen"] == 1
    memory.forget(store, alice, 4, first["id"])  # (its Undo is refused here: the dashboard was edited by hand above)
    assert store.preferences("dashboard", 4) == [] and store.preferences("user", alice) == []


def test_always_in_the_request_is_a_rule_at_once_and_a_new_value_starts_again(svc, store, mb, alice):
    p = arrange(svc, alice, 4, 2, said="always 2 charts per row please")
    svc.approve(alice, p["id"])
    r = store.preferences("dashboard", 4)[0]
    assert (r["source"], memory.in_force(r)) == ("said", True)
    assert store.preferences("user", alice)[0]["source"] == "repeated"  # a habit only after seen twice
    q = arrange(svc, alice, 4, 3)
    svc.approve(alice, q["id"])
    r = store.preferences("dashboard", 4)[0]
    assert (r["value"], r["seen"], r["source"]) == (3, 1, "repeated")  # changed mind: learned again from here


def test_a_colour_change_teaches_that_chart_types_colour(mb):
    p = {"kind": "format", "chart_id": 50, "args": {"color": "Red", "chart_id": 50}}
    assert memory.taught(p, _dash(mb, 4)) == [("color.bar", "red")]
    several = {"kind": "format", "chart_id": 50, "args": {"colors": [{"name": "x", "color": "red"}]}}
    assert memory.taught(several, _dash(mb, 4)) == []  # colours per series say nothing about the chart type


def _dash(mb, did):
    from app.integrations import metabase as m

    return m.get_dashboard(did)


# ---------------------------------------------------------------- said in chat: saved at once
def chat(svc, user, did, message, script):
    return svc.chat(user, did, message, Agent(FakeModel(script)))


def test_from_now_on_in_chat_is_saved_before_the_ai_answers(svc, store, mb, alice):
    out = chat(svc, alice, 4, "from now on put 3 charts per row", [Turn(text="Sure.")])
    assert "Remembered for this dashboard: 3 charts per row" in out["reply"]
    assert memory.rules(store, alice, 4)["per_row"]["value"] == 3
    other = memory.rules(store, alice, 6)
    assert other == {}  # the dashboard's rule, not the user's habit


def test_a_viewers_rule_is_their_own_habit(svc, store, mb, viewer):
    out = chat(svc, viewer, 4, "from now on make bar charts red", [Turn(text="Noted.")])
    assert "Remembered as your habit" in out["reply"]
    assert store.preferences("dashboard", 4) == [] and store.preferences("user", viewer)[0]["key"] == "color.bar"


def test_the_ai_gets_one_short_line(svc, store, mb, alice):
    store.remember("dashboard", 4, 4, alice, "per_row", 3, "said", "chat")
    store.remember("user", alice, 4, alice, "note.only_bars", "only use bar charts", "said", "chat")
    ctx = svc.context(alice, [4])
    built = contexts.build("v3", svc, alice, 4, ctx)
    line = built.system.splitlines()[-1]
    assert line.startswith("Remembered preferences (this dashboard: 3 charts per row | the user's habits: only use")
    assert "unless the user now asks otherwise" in line


# ---------------------------------------------------------------- applied in code
def test_a_new_chart_follows_the_dashboards_own_pattern(svc, store, mb, alice):
    p = new_bar(svc, alice, 4)  # four per row there: 6 wide, 5 tall
    svc.approve(alice, p["id"])
    assert placed(mb, 4, p["new_card_id"])[2:] == (6, 5)
    q = new_bar(svc, alice, 6, "More reds")  # both bar charts there are red: so is the new one
    assert mb.cards[q["new_card_id"]]["visualization_settings"]["series_settings"]["count"]["color"] == RED


def test_the_dashboards_rule_beats_its_pattern_and_the_users_habit(svc, store, mb, alice):
    store.remember("dashboard", 4, 4, alice, "per_row", 2, "said", "chat")
    store.remember("user", alice, 4, alice, "per_row", 3, "said", "chat")
    store.remember("user", alice, 4, alice, "color.bar", "green", "said", "chat")
    p = new_bar(svc, alice, 4)
    assert "(2 charts per row: this dashboard's rule; bar charts in green: your habit)" in p["new"]
    svc.approve(alice, p["id"])
    assert placed(mb, 4, p["new_card_id"])[2] == 12
    assert mb.cards[p["new_card_id"]]["visualization_settings"]["series_settings"]["count"]["color"] == "#88BF4D"


def test_the_users_habit_fills_in_where_the_dashboard_has_nothing(svc, store, mb, alice):
    store.remember("user", alice, 4, alice, "per_row", 3, "said", "chat")
    p = new_bar(svc, alice, 8)  # no charts yet: no pattern
    svc.approve(alice, p["id"])
    assert placed(mb, 8, p["new_card_id"])[2] == 8 and "(3 charts per row: your habit)" in p["new"]
    store.remember("user", alice, 4, alice, "per_row", 3, "said", "chat")
    look = memory.new_chart_look(memory.rules(store, alice, 4), _dash(mb, 4), None, "bar")
    assert look["size_x"] == 6 and look["why"] == []  # the dashboard's own pattern comes before the habit


def test_tidy_up_uses_the_dashboards_rule(svc, store, mb, alice):
    store.remember("dashboard", 4, 4, alice, "per_row", 2, "said", "chat")
    p = svc.propose_tool(alice, 4, "propose_arrange", {}, "tidy up the layout")
    assert p["arrange"]["per_row"] == 2


def test_a_new_dashboard_follows_the_users_habits(svc, store, mb, alice):
    store.remember("user", alice, 4, alice, "per_row", 3, "said", "chat")
    queries = [COUNT, {"metric": "count", "group_by": ["payment_mode"]},
               {"metric": "sum", "column": "amount", "group_by": ["city"]},
               {"metric": "sum", "column": "amount", "group_by": ["payment_mode"]}]  # fmt: skip
    charts = [{"title": f"C{i}", "display": "bar", "table": "orders", "query": q} for i, q in enumerate(queries)]
    p = svc.propose_tool(alice, 4, "propose_new_dashboard", {"name": "New one", "charts": charts}, "test")
    made = mb.dashboards[p["new_dashboard_id"]]["dashcards"]
    assert sorted((d["row"], d["col"], d["size_x"]) for d in made) == [(0, 0, 8), (0, 8, 8), (0, 16, 8), (6, 0, 24)]


# ---------------------------------------------------------------- the Preferences list
def test_preferences_list_and_who_may_remove(svc, store, mb, alice, viewer):
    rule = store.remember("dashboard", 4, 4, alice, "per_row", 3, "said", "chat")
    store.remember("user", viewer, 4, viewer, "color.bar", "red", "said", "chat")
    store.remember("user", viewer, 4, viewer, "chart_height", 8, "repeated", "abc")
    seen = svc.preferences(viewer, 4)
    assert seen["dashboard"] == [{"id": rule["id"], "text": "3 charts per row", "how": "said by alice@example.test",
                                  "active": True, "can_remove": False}]  # fmt: skip
    assert [(r["text"], r["active"]) for r in seen["mine"]] == [
        ("bar charts in red", True),
        ("charts 8 rows tall", False),
    ]
    assert "seen once" in seen["mine"][1]["how"]
    expect(403, svc.forget_preference, viewer, 4, rule["id"])  # a viewer cannot remove the dashboard's rule
    expect(404, svc.forget_preference, alice, 4, seen["mine"][0]["id"])  # nor anyone another user's habit
    svc.forget_preference(alice, 4, rule["id"])
    assert svc.preferences(alice, 4)["dashboard"] == []


def test_learning_never_breaks_an_approve(svc, store, mb, alice, monkeypatch):
    monkeypatch.setattr(memory, "learn", lambda *a: 1 / 0)
    p = arrange(svc, alice, 4, 2)
    assert svc.approve(alice, p["id"])["status"] == "applied"


def test_a_new_chart_goes_to_the_top_only_when_asked(svc, store, mb, alice):
    """Live: "add a bar chart showing number of orders per payment mode" -> the model put it at the top."""
    from app.ai.agent import Turn as T
    from tests.helpers import call, run_agent

    args = {"dashboard_id": 4, "title": "Orders by city", "display": "bar", "table": "orders", "query": COUNT,
            "position": "top"}  # fmt: skip
    res, _ = run_agent(svc, store, alice, 4, [call("propose_new_chart", **args), T(text="ok")],
                       "add a bar chart of orders by city")  # fmt: skip
    assert res["proposal"]["position"] == "bottom" and "at the top" not in res["proposal"]["new"]
    res, _ = run_agent(svc, store, alice, 4, [call("propose_new_chart", **args), T(text="ok")],
                       "add a bar chart of orders by city at the top")  # fmt: skip
    assert store.get_proposal(res["proposal"]["id"])["position"] == "top"
