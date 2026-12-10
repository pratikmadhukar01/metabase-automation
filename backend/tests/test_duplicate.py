"""Tests for duplicating a chart onto the dashboard and duplicating a whole dashboard. Run: python tests/test_duplicate.py"""

import copy
import os
import sys
import tempfile

os.environ.setdefault("METABASE_SECRET", "test-secret-test-secret-test-secret-32")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core import security  # noqa: E402
from app.db.store import Store  # noqa: E402
from app.integrations import metabase as m  # noqa: E402
from app.services.service import Service, ServiceError  # noqa: E402

cards = {
    c: {"id": c, "name": n, "display": d, "description": None, "visualization_settings": {}}
    for c, n, d in [(40, "Revenue", "scalar"), (41, "Trend", "bar"), (60, "Other chart", "bar")]
}


def dc(i, cid, row, col, sx, sy):
    return {
        "id": i,
        "card_id": cid,
        "row": row,
        "col": col,
        "size_x": sx,
        "size_y": sy,
        "parameter_mappings": [],
        "series": [],
        "visualization_settings": {},
        "dashboard_tab_id": None,
    }


dashboards = {
    4: {"id": 4, "name": "Sales", "parameters": [], "dc": [dc(1, 40, 0, 0, 6, 4), dc(2, 41, 0, 6, 18, 6)]},
    6: {"id": 6, "name": "Other", "parameters": [], "dc": [dc(9, 60, 0, 0, 12, 4)]},
}
nxt = {"id": 700, "dc": 5000}


def render(d):
    out = copy.deepcopy(d)
    out["dashcards"] = [dict(x, card=dict(cards[x["card_id"]])) for x in out.pop("dc")]
    return out


def fake(method, path, **kw):
    p = path.strip("/").split("/")
    j = kw.get("json") or {}
    if p[1] == "card":
        cid = int(p[2])
        if method == "GET":
            return dict(cards[cid])
        if method == "PUT":
            cards[cid].update({k: v for k, v in j.items() if k not in ("enable_embedding", "embedding_params")})
            return {}
        if method == "POST":
            c = dict(cards[cid])
            c["id"] = nxt["id"]
            nxt["id"] += 1
            cards[c["id"]] = c
            return c
        if method == "DELETE":
            del cards[cid]
            return {}
    did = int(p[2])
    if method == "GET":
        return render(dashboards[did])
    if method == "PUT":
        if "dashcards" in j:
            old = {x["id"]: x for x in dashboards[did]["dc"]}
            new = []
            for x in j["dashcards"]:
                if x["id"] < 0:
                    x = dict(x, id=nxt["dc"])
                    nxt["dc"] += 1
                new.append(dict(old.get(x["id"], {}), **x))
            dashboards[did]["dc"] = new
        return {}
    if method == "POST":
        d = copy.deepcopy(dashboards[did])
        d["id"] = nxt["id"]
        nxt["id"] += 1
        d["name"] = j["name"]
        for x in d["dc"]:
            x["id"] = nxt["dc"]
            nxt["dc"] += 1
            if j.get("is_deep_copy"):  # a deep copy has its own chart copies
                c = dict(cards[x["card_id"]])
                c["id"] = nxt["id"]
                nxt["id"] += 1
                cards[c["id"]] = c
                x["card_id"] = c["id"]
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
        return
    raise AssertionError(f"expected ServiceError {status}")


def card_ids(did):
    return [x["card_id"] for x in dashboards[did]["dc"]]


def main():
    store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
    svc = Service(store)
    alice = store.create_user("alice", security.hash_password("pw"))
    bob = store.create_user("bob", security.hash_password("pw"))
    store.add_dashboard(alice, 4, "Sales")
    store.add_dashboard(bob, 6, "Other")
    base_cards, base_dash = set(cards), set(dashboards)

    # ---- duplicate chart: preview = draft dashboard with the copy added at the bottom
    live = copy.deepcopy(dashboards[4]["dc"])
    p = svc.propose_duplicate_chart(alice, 4, 41, "Trend (line)", "line", "copy the trend as a line")
    new_card = store.get_proposal(p["id"])["new_card_id"]
    assert p["kind"] == "duplicate_chart" and dashboards[4]["dc"] == live
    assert (
        cards[new_card]["name"] == "Trend (line)"
        and cards[new_card]["display"] == "line"
        and cards[41]["display"] == "bar"
    )
    assert new_card in card_ids(p["draft_id"]) and 41 in card_ids(p["draft_id"])
    bottom = max(x["row"] + x["size_y"] for x in dashboards[4]["dc"])
    assert next(x for x in dashboards[p["draft_id"]]["dc"] if x["card_id"] == new_card)["row"] == bottom
    assert svc.embed_token(alice, "dashboard", p["draft_id"])
    expect(403, svc.embed_token, bob, "dashboard", p["draft_id"])
    print("1 duplicate chart: copy made and added to a DRAFT dashboard; live dashboard and original chart untouched")

    # ---- reject cleans up both the draft dashboard and the chart copy
    svc.reject(alice, p["id"])
    assert set(cards) == base_cards and set(dashboards) == base_dash
    print("2 reject deletes the draft dashboard and the chart copy")

    # ---- approve keeps the chart copy on the live dashboard; undo removes it again
    p = svc.propose_duplicate_chart(alice, 4, 41)
    new_card = store.get_proposal(p["id"])["new_card_id"]
    assert cards[new_card]["name"] == "Copy of Trend"
    svc.approve(alice, p["id"])
    assert new_card in card_ids(4) and new_card in cards and set(dashboards) == base_dash
    assert [b["name"] for b in store.backups_for(p["id"])] == ["duplicate_chart_4"]
    svc.undo(alice, p["id"])
    assert card_ids(4) == [40, 41] and new_card not in cards
    print("3 approve puts the copy on the live dashboard with a backup; undo removes it and deletes the copy")

    # ---- stale and refusals
    p = svc.propose_duplicate_chart(alice, 4, 40)
    dashboards[4]["dc"][0]["size_x"] = 8
    expect(409, svc.approve, alice, p["id"])
    assert (
        store.get_proposal(p["id"])["status"] == "stale" and set(cards) == base_cards and set(dashboards) == base_dash
    )
    dashboards[4]["dc"][0]["size_x"] = 6
    expect(400, svc.propose_duplicate_chart, alice, 4, 60)  # bob's chart
    expect(400, svc.propose_duplicate_chart, alice, 4, 41, None, "banana")
    expect(403, svc.propose_duplicate_chart, alice, 6, 60)
    w = svc.propose_duplicate_chart(alice, 4, 41, None, "scalar")
    svc.reject(alice, w["id"])
    print("4 changed dashboard blocks approve; other users' charts and bad chart types refused")

    # ---- duplicate dashboard
    before = set(dashboards)
    d = svc.propose_duplicate_dashboard(alice, 4, "Sales (my copy)", "copy dashboard")
    nd = d["draft_id"]
    assert d["kind"] == "duplicate_dashboard" and nd in dashboards and dashboards[nd]["name"] == "Sales (my copy)"
    assert set(card_ids(nd)).isdisjoint({40, 41})  # its own chart copies
    assert [x["id"] for x in svc.dashboards(alice)] == [4]  # not assigned until approved
    assert svc.embed_token(alice, "dashboard", nd)
    out = svc.approve(alice, d["id"])
    assert sorted(x["id"] for x in svc.dashboards(alice)) == sorted([4, nd]) and svc.embed_token(alice, "dashboard", nd)
    expect(403, svc.embed_token, bob, "dashboard", nd)
    assert out["new_dashboard_id"] == nd and nd in dashboards
    copy_cards = set(card_ids(nd))
    svc.undo(alice, d["id"])
    assert nd not in dashboards and not (copy_cards & set(cards)) and [x["id"] for x in svc.dashboards(alice)] == [4]
    print(
        "5 duplicate dashboard: deep copy previewed, assigned to the user on approve, removed with its charts on undo"
    )

    # ---- reject / expiry of a dashboard copy leaves nothing behind
    d = svc.propose_duplicate_dashboard(alice, 4)
    copy_cards = set(card_ids(d["draft_id"]))
    assert dashboards[d["draft_id"]]["name"] == "Copy of Sales"
    svc.reject(alice, d["id"])
    svc.propose_duplicate_dashboard(alice, 4)  # left pending on purpose: cleanup removes it
    assert svc.cleanup(-1) == 1
    assert set(dashboards) == before and set(cards) == base_cards
    expect(403, svc.propose_duplicate_dashboard, alice, 6)
    print("6 rejected and expired dashboard copies are deleted with their charts; other users' dashboards refused")

    # ---- a failed preview leaves nothing behind
    before_cards = set(cards)
    real = m.update_dashboard

    def boom(did, fields):
        if did not in (4, 6):
            raise m.MetabaseError("boom")
        return real(did, fields)

    m.update_dashboard = boom
    expect(502, svc.propose_duplicate_chart, alice, 4, 41)
    m.update_dashboard = real
    assert set(cards) == before_cards and set(dashboards) == before
    print("7 failed preview leaves no stray chart copy or draft dashboard")
    print("\nALL DUPLICATE TESTS PASSED")


if __name__ == "__main__":
    main()
