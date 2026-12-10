"""Tests for layout changes (move/resize/remove with a draft-dashboard preview) and chart-type warnings.
Run:  python tests/test_layout.py"""

import copy
import os
import sys
import tempfile

os.environ.setdefault("METABASE_SECRET", "test-secret-test-secret-test-secret-32")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.ai import tools  # noqa: E402
from app.core import security  # noqa: E402
from app.db.store import Store  # noqa: E402
from app.integrations import metabase as m  # noqa: E402
from app.services.service import Service, ServiceError  # noqa: E402


def dc(i, cid, row, col, sx, sy, name=None, tab_id=None, viz=None):
    return {
        "id": i,
        "card_id": cid,
        "row": row,
        "col": col,
        "size_x": sx,
        "size_y": sy,
        "parameter_mappings": [],
        "series": [],
        "visualization_settings": viz or {},
        "dashboard_tab_id": tab_id,
        "card": {"id": cid, "name": name or f"Chart {cid}", "display": "bar", "description": None},
    }


dashboards = {
    4: {
        "id": 4,
        "name": "Sales",
        "parameters": [],
        "tabs": [],
        "dashcards": [
            dc(1, 40, 0, 0, 6, 4, "Revenue"),
            dc(2, 41, 0, 6, 18, 4, "Trend"),
            dc(3, 42, 4, 0, 12, 6, "By Mode"),
            dc(4, 43, 4, 12, 12, 6, "By City"),
        ],
    },
    6: {"id": 6, "name": "Other", "parameters": [], "tabs": [], "dashcards": [dc(9, 60, 0, 0, 12, 4)]},
    7: {
        "id": 7,
        "name": "Single Tab",
        "parameters": [],
        "tabs": [{"id": 10, "dashboard_id": 7, "name": "Overview", "position": 0}],
        "dashcards": [
            dc(11, 70, 0, 0, 12, 4, "Orders", tab_id=10, viz={"graph.show_values": True}),
            dc(12, 71, 0, 12, 12, 4, "Profit", tab_id=10),
        ],
    },
    8: {
        "id": 8,
        "name": "Multi Tab",
        "parameters": [],
        "tabs": [
            {"id": 20, "dashboard_id": 8, "name": "Tab A", "position": 0},
            {"id": 21, "dashboard_id": 8, "name": "Tab B", "position": 1},
        ],
        "dashcards": [
            dc(21, 80, 0, 0, 12, 4, "A1", tab_id=20),
            dc(22, 81, 4, 0, 12, 4, "A2", tab_id=20),
            dc(23, 82, 0, 0, 12, 4, "B1", tab_id=21),
        ],
    },
}
nxt = [500, 900]
writes = []


def fake(method, path, **kw):
    p = path.strip("/").split("/")
    if p[1] == "card":
        return {"data": {"rows": [[i] for i in range(12)]}}
    did = int(p[2])
    if method == "GET":
        return copy.deepcopy(dashboards[did])
    writes.append((method, path))
    if method == "PUT":
        j = kw["json"]
        if "tabs" in j:
            dashboards[did]["tabs"] = copy.deepcopy(j["tabs"])
        elif "dashcards" in j and dashboards[did].get("tabs"):
            # Simulate Metabase FK_REPORT_DASHBOARDCARD_REF_DASHBOARD_TAB_ID when tabs are omitted
            raise m.MetabaseError("PUT /api/dashboard -> HTTP 500: FK_REPORT_DASHBOARDCARD_REF_DASHBOARD_TAB_ID")
        valid_tabs = {t["id"] for t in dashboards[did].get("tabs", [])}
        if "dashcards" in j:
            for d in j["dashcards"]:
                tid = d.get("dashboard_tab_id")
                if tid is not None and tid not in valid_tabs:
                    raise m.MetabaseError(
                        "PUT /api/dashboard -> HTTP 500: FK_REPORT_DASHBOARDCARD_REF_DASHBOARD_TAB_ID"
                    )
            old = {d["id"]: d for d in dashboards[did]["dashcards"]}
            new = []
            for d in j["dashcards"]:
                if d["id"] < 0:  # a re-added card gets a fresh id
                    d = dict(d, id=nxt[1])
                    nxt[1] += 1
                base = old.get(d["id"], {})
                merged = dict(
                    base,
                    **d,
                    card=base.get("card")
                    or {"id": d["card_id"], "name": f"Chart {d['card_id']}", "display": "bar", "description": None},
                )
                if "dashboard_tab_id" not in d:
                    merged["dashboard_tab_id"] = None
                new.append(merged)
            dashboards[did]["dashcards"] = new
        return {}
    if method == "POST":
        d = copy.deepcopy(dashboards[did])
        d["id"] = nxt[0]
        d["name"] = kw["json"]["name"]
        tab_map = {}
        for t in d.get("tabs", []):
            old_tid = t["id"]
            new_tid = old_tid + 1000 * (nxt[0] - 499)
            tab_map[old_tid] = new_tid
            t["id"] = new_tid
            t["dashboard_id"] = d["id"]
        for x in d["dashcards"]:
            x["id"] += 1000 * (nxt[0] - 499)  # the copy has its own dashcard ids
            if x.get("dashboard_tab_id") in tab_map:
                x["dashboard_tab_id"] = tab_map[x["dashboard_tab_id"]]
        nxt[0] += 1
        dashboards[d["id"]] = d
        return d
    if method == "DELETE":
        del dashboards[did]
        return {}


m.mb = fake


def expect(status, fn, *a, **k):
    try:
        fn(*a, **k)
    except ServiceError as e:
        assert e.status == status, f"expected {status}, got {e.status}: {e.message}"
        return e
    raise AssertionError(f"expected ServiceError {status}")


def pos(did, cid):
    d = next(x for x in dashboards[did]["dashcards"] if x["card_id"] == cid)
    return (d["row"], d["col"], d["size_x"], d["size_y"])


def no_overlap(did):
    cs = dashboards[did]["dashcards"]
    return not any(tools._overlap(a, b) for i, a in enumerate(cs) for b in cs[i + 1 :])


def main():
    # ---- grid math (pure)
    cards = tools.clean_dashcards(dashboards[4]["dashcards"])
    out = tools.apply_layout(cards, 1, "full_width")
    me = next(c for c in out if c["id"] == 1)
    assert (me["col"], me["size_x"]) == (0, 24) and all(
        not tools._overlap(a, b) for i, a in enumerate(out) for b in out[i + 1 :]
    )
    out = tools.apply_layout(cards, 3, "move_to_top")
    assert next(c for c in out if c["id"] == 3)["row"] == 0 and all(
        not tools._overlap(a, b) for i, a in enumerate(out) for b in out[i + 1 :]
    )
    assert [c["id"] for c in tools.apply_layout(cards, 2, "remove")] == [1, 3, 4]
    up = tools.apply_layout(cards, 3, "move_up")
    assert (
        next(c for c in up if c["id"] == 3)["row"] == 0 and next(c for c in up if c["id"] == 1)["row"] > 0
    )  # swaps with what was above
    for act in tools.LAYOUT_ACTIONS:
        out = tools.apply_layout(cards, 3, act)
        assert all(not tools._overlap(a, b) for i, a in enumerate(out) for b in out[i + 1 :]), act
        assert all(0 <= c["col"] and c["col"] + c["size_x"] <= 24 for c in out), act
    print("1 grid math: every action keeps cards on the 24-column grid with no overlaps")

    store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
    svc = Service(store)
    alice = store.create_user("alice", security.hash_password("pw"))
    bob = store.create_user("bob", security.hash_password("pw"))
    store.add_dashboard(alice, 4, "Sales")
    store.add_dashboard(alice, 7, "Single Tab")
    store.add_dashboard(alice, 8, "Multi Tab")
    store.add_dashboard(bob, 6, "Other")

    # ---- preview = draft dashboard, live untouched
    live_before = copy.deepcopy(dashboards[4]["dashcards"])
    p = svc.propose_layout(alice, 4, 41, "full_width", "make trend full width")
    assert p["kind"] == "layout" and p["draft_id"] in dashboards and p["draft_id"] != 4
    assert dashboards[4]["dashcards"] == live_before
    assert pos(p["draft_id"], 41) == (0, 0, 24, 4) and no_overlap(p["draft_id"])
    assert "24 of 24 columns" in p["new"] and "18 of 24" in p["old"]
    assert svc.embed_token(alice, "dashboard", p["draft_id"])
    expect(403, svc.embed_token, bob, "dashboard", p["draft_id"])
    print("2 preview is a rearranged draft dashboard; live dashboard untouched; only the owner can view it")

    # ---- approve applies the same layout, backup saved, draft gone; undo restores
    svc.approve(alice, p["id"])
    assert pos(4, 41) == (0, 0, 24, 4) and no_overlap(4) and p["draft_id"] not in dashboards
    assert [b["name"] for b in store.backups_for(p["id"])] == ["layout_4"]
    svc.undo(alice, p["id"])
    assert sorted(tools.signature(dashboards[4]["dashcards"])) == sorted(tools.signature(live_before))
    print("3 approve applies with a backup; undo restores every position")

    # ---- remove: only from the dashboard; undo puts it back
    r = svc.propose_layout(alice, 4, 43, "remove", "delete the city chart")
    assert r["new"] == "Removed from this dashboard" and 43 not in [
        x["card_id"] for x in dashboards[r["draft_id"]]["dashcards"]
    ]
    svc.approve(alice, r["id"])
    assert [x["card_id"] for x in dashboards[4]["dashcards"]] == [40, 41, 42]
    svc.undo(alice, r["id"])
    assert sorted(x["card_id"] for x in dashboards[4]["dashcards"]) == [40, 41, 42, 43] and pos(4, 43) == (4, 12, 12, 6)
    print("4 remove takes the chart off this dashboard only; undo re-adds it in the same place")

    # ---- stale and undo-conflict
    s = svc.propose_layout(alice, 4, 40, "wider", "x")
    dashboards[4]["dashcards"][1]["size_y"] = 9  # someone else edited the layout
    expect(409, svc.approve, alice, s["id"])
    assert store.get_proposal(s["id"])["status"] == "stale"
    dashboards[4]["dashcards"][1]["size_y"] = 4
    s2 = svc.propose_layout(alice, 4, 40, "wider", "x")
    svc.approve(alice, s2["id"])
    dashboards[4]["dashcards"][1]["row"] += 1
    expect(409, svc.undo, alice, s2["id"])
    print("5 changed layout blocks approve; a later layout edit blocks undo")

    # ---- refusals
    dashboards[4]["dashcards"][1]["row"] -= 1
    expect(400, svc.propose_layout, alice, 4, 60, "wider", "x")  # bob's chart
    expect(400, svc.propose_layout, alice, 4, 41, "explode", "x")
    expect(403, svc.propose_layout, alice, 6, 60, "wider", "x")
    expect(400, svc.propose_layout, alice, 4, 40, "move_to_top", "x")  # already at the top-left: no-op refused
    print("6 other users' charts, unknown actions and other dashboards refused")

    # ---- failed preview leaves nothing behind; cleanup removes old drafts
    before = set(dashboards)
    real = m.update_dashboard

    def boom(did, fields):
        if did not in (4, 6, 7, 8):
            raise m.MetabaseError("boom")
        return real(did, fields)

    m.update_dashboard = boom
    expect(502, svc.propose_layout, alice, 4, 42, "taller", "x")
    m.update_dashboard = real
    assert set(dashboards) == before
    old = svc.propose_layout(alice, 4, 42, "taller", "x")
    assert svc.cleanup(-1) == 1 and old["draft_id"] not in dashboards
    print("7 failed preview leaves no draft; old layout drafts are cleaned up")

    # ---- tabbed dashboards: single tab, multi-tab, and invalid tab rejection before Metabase write
    t1 = svc.propose_layout(alice, 7, 70, "full_width", "single tab full width")
    assert t1["draft_id"] in dashboards and len(dashboards[t1["draft_id"]]["tabs"]) == 1
    assert dashboards[t1["draft_id"]]["tabs"][0]["id"] != 10  # draft has its own tab IDs
    svc.approve(alice, t1["id"])
    assert pos(7, 70) == (0, 0, 24, 4) and t1["draft_id"] not in dashboards
    c70 = next(x for x in dashboards[7]["dashcards"] if x["card_id"] == 70)
    assert (
        c70["id"] == 11
        and c70["dashboard_tab_id"] == 10
        and c70["visualization_settings"] == {"graph.show_values": True}
    )
    assert len(dashboards[7]["tabs"]) == 1 and dashboards[7]["tabs"][0]["id"] == 10

    # Multi-tab: moving card on Tab A (id 20) does not disturb card on Tab B (id 21) at (0, 0)
    t2 = svc.propose_layout(alice, 8, 81, "move_to_top", "move A2 to top of Tab A")
    assert t2["draft_id"] in dashboards
    svc.approve(alice, t2["id"])
    assert pos(8, 81) == (0, 0, 12, 4)
    assert pos(8, 82) == (0, 0, 12, 4)  # card on Tab B untouched
    assert next(x for x in dashboards[8]["dashcards"] if x["card_id"] == 82)["dashboard_tab_id"] == 21

    # Invalid tab references are rejected BEFORE making any Metabase PUT request
    writes.clear()
    try:
        tools.validate_dashboard_payload(
            dashboards[7],
            {
                "dashcards": [dict(tools.clean_dashcards(dashboards[7]["dashcards"])[0], dashboard_tab_id=999)],
                "tabs": tools.clean_tabs(dashboards[7]["tabs"]),
            },
        )
        raise AssertionError("expected LayoutValidationError")
    except tools.LayoutValidationError as e:
        assert "999" in str(e)
    try:
        tools.validate_dashboard_payload(
            dashboards[4],
            {
                "dashcards": [dict(tools.clean_dashcards(dashboards[4]["dashcards"])[0], dashboard_tab_id=10)],
                "tabs": [],
            },
        )
        raise AssertionError("expected LayoutValidationError")
    except tools.LayoutValidationError as e:
        assert "no tabs" in str(e)
    bad_p = svc.propose_layout(alice, 7, 71, "wider", "x")
    dashboards[7]["dashcards"][1]["dashboard_tab_id"] = 999  # corrupt tab ref in Metabase state
    writes.clear()
    expect(400, svc.approve, alice, bad_p["id"])
    assert writes == [], f"Invalid tab reference must be rejected before PUT, got {writes}"
    dashboards[7]["dashcards"][1]["dashboard_tab_id"] = 10
    svc.reject(alice, bad_p["id"])
    print("8 single-tab, multi-tab, and invalid-tab pre-validation work; zero Metabase writes on invalid tab")

    # ---- chart-type warnings
    meta = [{"name": "city", "base_type": "type/Text"}, {"name": "rev", "base_type": "type/Float"}]
    card = {"id": 1, "result_metadata": meta}
    assert tools.display_warnings(card, "bar") == [] and tools.display_warnings(card, "table") == []
    assert "slices" in tools.display_warnings(card, "pie")[0]  # 12 rows from the fake
    assert "mislead" in tools.display_warnings(card, "line")[0]
    assert "single value" in tools.display_warnings(card, "scalar")[0]
    assert "two numeric" in tools.display_warnings(card, "scatter")[0]
    assert tools.display_warnings({"id": 2}, "pie") == []
    print(
        "8 chart-type warnings: pie with many slices, line over text, scalar with many columns, scatter, none when fine"
    )
    print("\nALL LAYOUT TESTS PASSED")


if __name__ == "__main__":
    main()
