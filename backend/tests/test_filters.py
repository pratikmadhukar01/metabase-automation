"""Tests for the dashboard-filter change (draft dashboard preview, approve, stale check, undo), using a fake Metabase.
Run:  python tests/test_filters.py"""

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

dashboards = {
    4: {
        "id": 4,
        "name": "Sales Overview",
        "dashcards": [{"card": {"id": 40, "name": "Revenue", "display": "bar", "description": None}}],
        "parameters": [
            {"id": "p-city", "name": "City", "slug": "city", "type": "string/=", "default": None},
            {"id": "p-date", "name": "Date", "slug": "date", "type": "date/all-options"},
            {"id": "p-qty", "name": "Min Qty", "slug": "qty", "type": "number/>="},
        ],
    },
    6: {
        "id": 6,
        "name": "Marketing",
        "dashcards": [],
        "parameters": [{"id": "p-ch", "name": "Channel", "slug": "ch", "type": "string/="}],
    },
}
VALUES = {"p-city": [["Mumbai"], ["Delhi"], ["Pune"]]}
calls = []
nxt = [200]


def fake(method, path, **kw):
    p = path.strip("/").split("/")
    calls.append((method, path))
    if p[1] != "dashboard":
        return {}
    did = int(p[2])
    if len(p) >= 5 and p[3] == "params":
        if p[4] not in VALUES:
            raise m.MetabaseError("no values")
        return {"values": VALUES[p[4]]}
    if method == "GET":
        return copy.deepcopy(dashboards[did])
    if method == "PUT":
        dashboards[did].update(
            {k: v for k, v in kw["json"].items() if k not in ("enable_embedding", "embedding_params")}
        )
        return {}
    if method == "POST" and p[-1] == "copy":
        d = copy.deepcopy(dashboards[did])
        d["id"] = nxt[0]
        d["name"] = kw["json"]["name"]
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


def default_of(did, pid):
    return next(x for x in dashboards[did]["parameters"] if x["id"] == pid).get("default")


def main():
    store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
    svc = Service(store)
    alice = store.create_user("alice", security.hash_password("pw"))
    bob = store.create_user("bob", security.hash_password("pw"))
    store.add_dashboard(alice, 4, "Sales Overview")
    store.add_dashboard(bob, 6, "Marketing")

    # tools: list and validate
    ctx = svc.context(alice, [4])
    names = [f["name"] for f in tools.run_tool(ctx, "list_filters", {"dashboard_id": 4})["filters"]]
    assert names == ["City", "Date", "Min Qty"]
    assert tools.run_tool(ctx, "list_filters", {"dashboard_id": 6})["error"]  # not alice's
    assert (
        "no filter called"
        in tools.run_tool(ctx, "propose_filter", {"dashboard_id": 4, "filter_name": "Region", "new_value": "x"})[
            "error"
        ]
    )
    assert (
        "not a value"
        in tools.run_tool(ctx, "propose_filter", {"dashboard_id": 4, "filter_name": "City", "new_value": "Atlantis"})[
            "error"
        ]
    )
    assert (
        "already"
        in tools.run_tool(ctx, "propose_filter", {"dashboard_id": 4, "filter_name": "City", "new_value": "all"})[
            "error"
        ]
    )
    assert (
        "use one of"
        in tools.run_tool(ctx, "propose_filter", {"dashboard_id": 4, "filter_name": "Date", "new_value": "someday"})[
            "error"
        ]
    )
    assert (
        "not a number"
        in tools.run_tool(ctx, "propose_filter", {"dashboard_id": 4, "filter_name": "Min Qty", "new_value": "lots"})[
            "error"
        ]
    )
    print("1 filters listed; unknown filter, bad value, no-op, foreign dashboard refused")

    # preview builds a DRAFT dashboard, live one untouched
    p = svc.propose_filter(alice, 4, "city", "mumbai", "show only Mumbai")  # name and case are forgiving
    assert p["kind"] == "filter" and p["new"] == "Mumbai" and p["old"] == "All values"
    assert p["draft_id"] in dashboards and p["draft_id"] != 4
    assert default_of(p["draft_id"], "p-city") == ["Mumbai"] and default_of(4, "p-city") is None
    assert dashboards[p["draft_id"]]["name"].startswith("[Draft]")
    print("2 preview = draft dashboard with the filter set; live dashboard untouched")

    # embed access: the owner may view the draft dashboard, others may not
    assert svc.embed_token(alice, "dashboard", p["draft_id"])
    expect(403, svc.embed_token, bob, "dashboard", p["draft_id"])
    expect(403, svc.embed_token, alice, "question", p["draft_id"])  # a dashboard draft is not a chart draft
    print("3 only the owner can view the draft dashboard")

    # a newer proposal replaces the old draft
    first = p["draft_id"]
    p2 = svc.propose_filter(alice, 4, "City", "Delhi", "actually Delhi")
    assert first not in dashboards and p2["draft_id"] in dashboards
    assert store.get_proposal(p["id"])["status"] == "superseded"
    print("4 new proposal supersedes the old one and deletes its draft")

    # reject deletes the draft, nothing changes
    svc.reject(alice, p2["id"])
    assert p2["draft_id"] not in dashboards and default_of(4, "p-city") is None
    print("5 reject deletes the draft dashboard; live unchanged")

    # approve: backup, apply, draft removed; undo restores
    p3 = svc.propose_filter(alice, 4, "City", "Pune", "Pune please")
    out = svc.approve(alice, p3["id"])
    assert out["status"] == "applied" and default_of(4, "p-city") == ["Pune"] and p3["draft_id"] not in dashboards
    assert [b["name"] for b in store.backups_for(p3["id"])] == ["dashboard_4"]
    assert len(dashboards[4]["parameters"]) == 3  # other filters kept
    svc.undo(alice, p3["id"])
    assert default_of(4, "p-city") is None
    print("6 approve applies with a backup; undo restores the old filter list")

    # stale check on approve
    p4 = svc.propose_filter(alice, 4, "City", "Mumbai", "x")
    dashboards[4]["parameters"][0]["default"] = ["Delhi"]  # someone else changed it
    expect(409, svc.approve, alice, p4["id"])
    assert store.get_proposal(p4["id"])["status"] == "stale" and default_of(4, "p-city") == ["Delhi"]
    print("7 stale filter blocks approve")

    # undo refuses if changed again
    dashboards[4]["parameters"][0]["default"] = None
    p5 = svc.propose_filter(alice, 4, "City", "Mumbai", "x")
    svc.approve(alice, p5["id"])
    dashboards[4]["parameters"][0]["default"] = ["Pune"]
    expect(409, svc.undo, alice, p5["id"])
    assert default_of(4, "p-city") == ["Pune"]
    print("8 undo refuses to overwrite a newer edit")

    # clear, date and number filters
    dashboards[4]["parameters"][0]["default"] = ["Mumbai"]
    pc = svc.propose_filter(alice, 4, "City", "all", "clear")
    svc.approve(alice, pc["id"])
    assert default_of(4, "p-city") is None
    pd = svc.propose_filter(alice, 4, "Date", "Past 30 days", "x")
    assert default_of(pd["draft_id"], "p-date") == "past30days"
    svc.approve(alice, pd["id"])
    pq = svc.propose_filter(alice, 4, "Min Qty", "5", "x")
    assert default_of(pq["draft_id"], "p-qty") == [5]
    svc.reject(alice, pq["id"])
    print("9 clear, date and number filters work")

    # failed preview leaves no stray draft
    before = set(dashboards)
    real = m.update_dashboard

    def boom(did, fields):
        if did not in (4, 6):
            raise m.MetabaseError("boom")
        return real(did, fields)

    m.update_dashboard = boom
    expect(502, svc.propose_filter, alice, 4, "City", "Delhi", "x")
    m.update_dashboard = real
    assert set(dashboards) == before and not store.pending_for(alice, 4)
    print("10 failed preview leaves no stray draft dashboard")

    # cleanup of an old filter draft; foreign dashboard refused
    old = svc.propose_filter(alice, 4, "City", "Delhi", "x")
    assert svc.cleanup(-1) == 1 and old["draft_id"] not in dashboards
    expect(403, svc.propose_filter, alice, 6, "Channel", "x", "x")
    print("11 expired filter drafts cleaned up; other users' dashboards refused")
    print("\nALL FILTER TESTS PASSED")


if __name__ == "__main__":
    main()
