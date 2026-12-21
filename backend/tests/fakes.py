"""One in-memory fake Metabase for all tests. Each test file passes in its own small sample data.

    fake = FakeMetabase(cards={...}, dashboards={...})
    monkeypatch.setattr(metabase, "mb", fake)        # (the `use` helper below does this)

Dashboards hold `dashcards` WITHOUT the chart inside; like the real Metabase, a GET adds each chart
from `cards`. Every request is in `fake.log`; changes (not reads) are also in `fake.writes`.
"""

import copy

from app.integrations import metabase as m
from app.integrations import shapes

EMBED_KEYS = ("enable_embedding", "embedding_params")


def dashcard(i, card_id, row=0, col=0, size_x=12, size_y=4, tab_id=None, viz=None, mappings=None):
    """One chart's place on a dashboard."""
    return {
        "id": i,
        "card_id": card_id,
        "row": row,
        "col": col,
        "size_x": size_x,
        "size_y": size_y,
        "parameter_mappings": mappings or [],
        "series": [],
        "visualization_settings": viz or {},
        "dashboard_tab_id": tab_id,
    }


def card(cid, name, display="bar", **extra):
    """One chart (Metabase calls charts 'cards')."""
    return {"id": cid, "name": name, "display": display, "description": None, "visualization_settings": {}, **extra}


def columns_of(sql):
    """Pretend database: the result columns are the AS names (or bare names) of the SELECT list.
    A query containing BADCOL fails, like a query naming a column that does not exist."""
    if "BADCOL" in sql:
        return None
    head = sql.split(" FROM ")[0].replace("SELECT", "", 1)
    out = []
    for part in head.split(","):
        part = part.strip()
        out.append(part.split(" AS ")[-1].strip() if " AS " in part else part.split(".")[-1])
    return out


class FakeMetabase:
    def __init__(self, cards, dashboards, param_values=None, metadata=None, rows=3, next_id=1000):
        self.cards = copy.deepcopy(cards)
        self.dashboards = copy.deepcopy(dashboards)
        self.param_values = param_values or {}  # filter id -> list of values
        self.metadata = metadata or {"tables": []}  # what /api/database/<id>/metadata returns
        # what /api/database returns: the databases the user may see (SQL allowed, default schema)
        self.databases = [{"id": 2, "name": "Analytics DB", "engine": "postgres", "native_permissions": "write",
                           "default_schema": "public"}]  # fmt: skip
        # the signed-in user and Metabase's permission graph: group 1 may write SQL on database 2
        self.user = {"id": 1, "email": "alice@example.test", "is_superuser": False, "group_ids": [1]}
        self.rights = {1: {"view-data": "unrestricted", "create-queries": "query-builder-and-native"}}
        self.rows = rows  # rows a chart query returns
        self.slow = False  # chart queries time out (answers from data)
        self.datasets = []  # unsaved queries run (answers from data, part B)
        self.log, self.writes, self.embedding_calls = [], [], []
        self.created = []  # ('card' or 'dashboard', id) made with POST
        self._next = {"id": next_id, "dc": 5000}

    # ---- helpers for tests
    def card_ids(self, did):
        return [x["card_id"] for x in self.dashboards[did]["dashcards"]]

    def place(self, did, card_id):
        """(row, col, width, height) of a chart on a dashboard."""
        d = next(x for x in self.dashboards[did]["dashcards"] if x["card_id"] == card_id)
        return (d["row"], d["col"], d["size_x"], d["size_y"])

    def default_of(self, did, param_id):
        return next(x for x in self.dashboards[did]["parameters"] if x["id"] == param_id).get("default")

    # ---- the fake API
    def _new(self, kind):
        self._next[kind] += 1
        return self._next[kind]

    def _render(self, d):
        out = copy.deepcopy(d)
        out["dashcards"] = [
            dict(x, card=copy.deepcopy(self.cards[x["card_id"]]) if x.get("card_id") in self.cards else None)
            for x in out["dashcards"]
        ]
        return out

    def __call__(self, method, path, **kw):
        self.log.append((method, path))
        p = path.strip("/").split("/")
        j = kw.get("json") or {}
        is_query = (len(p) > 3 and p[3] == "query") or p[-1] == "query" or p[1] == "dataset"  # a query writes nothing
        if method != "GET" and not is_query:
            self.writes.append((method, path))
        if p[1] == "user" and p[2:] == ["current"]:
            return copy.deepcopy(self.user)
        if p[1] == "permissions":  # /api/permissions/graph/db/<id>
            return {"groups": {str(g): {p[4]: copy.deepcopy(r)} for g, r in self.rights.items()}}
        if p[1] == "database":
            if len(p) == 2:
                return {"data": copy.deepcopy(self.databases)}
            db = next((d for d in self.databases if str(d["id"]) == p[2]), None)
            if db is None:
                raise m.MetabaseError("You don't have permissions to do that.")
            return copy.deepcopy(self.metadata) if len(p) > 3 else copy.deepcopy(db)
        if p[1] in ("card", "dashboard") and len(p) == 2 and method == "POST":  # create a new chart / dashboard
            new = {"id": self._new("id"), "description": None, **copy.deepcopy(j)}
            if p[1] == "card":
                new.setdefault("visualization_settings", {})
                self.cards[new["id"]] = new
                self._show_in_dashboard(new)
            else:
                new.update(parameters=[], dashcards=[], tabs=[])
                self.dashboards[new["id"]] = new
            self.created.append((p[1], new["id"]))
            return copy.deepcopy(new)
        if p[1] == "dataset" and method == "POST":  # a query saved nowhere (answers from data)
            from evals.fake_metabase import pretend_query_result

            self.datasets.append(j)
            by_id = {
                f["id"]: f["name"] for t in (self.metadata or {}).get("tables") or [] for f in t.get("fields") or []
            }
            return pretend_query_result(j, by_id)
        if p[1] == "card":
            return self._card(method, int(p[2]), p[3] if len(p) > 3 else None, j)
        if p[1] == "dashboard" and len(p) == 2 and method == "GET":  # the list (like Metabase: not in the trash)
            return [{"id": d["id"], "name": d.get("name")} for d in self.dashboards.values() if not d.get("archived")]
        if p[1] == "dashboard":
            return self._dashboard(method, int(p[2]), p[3:], j)
        raise m.MetabaseError(f"{method} {path} -> HTTP 404: the fake does not know this endpoint")

    def _show_in_dashboard(self, card):
        """Metabase adds a chart saved inside a dashboard (a Dashboard Question) to that dashboard straight away."""
        d = self.dashboards.get(card.get("dashboard_id"))
        if d is not None:
            d.setdefault("dashcards", []).append(
                {
                    "id": self._new("id"),
                    "card_id": card["id"],
                    "row": 99,
                    "col": 0,
                    "size_x": 6,
                    "size_y": 4,
                    "dashboard_tab_id": None,
                    "parameter_mappings": [],
                    "visualization_settings": {},
                }
            )

    def _card(self, method, cid, action, j):
        if cid not in self.cards:
            raise m.MetabaseError(f"card {cid} -> HTTP 404: Not found.")
        c = self.cards[cid]
        if action == "query":
            sql = shapes.native_sql(c)
            cols = columns_of(sql) if sql else [x["name"] for x in c.get("result_metadata") or []]
            if cols is None:
                return {"status": "failed", "error": 'column "badcol" does not exist'}
            return {"data": {"cols": [{"name": x} for x in cols], "rows": [[1] * len(cols)] * self.rows}}
        if action == "copy":  # like Metabase: a Dashboard Question's copy stays in (and shows on) its dashboard
            new = copy.deepcopy(c)
            new["id"] = self._new("id")
            self.cards[new["id"]] = new
            self._show_in_dashboard(new)
            return copy.deepcopy(new)
        if method == "GET":
            return copy.deepcopy(c)
        if method == "PUT":
            if "enable_embedding" in j:
                self.embedding_calls.append(("card", cid, j))
            c.update({k: copy.deepcopy(v) for k, v in j.items() if k not in EMBED_KEYS})
            return {}
        if method == "DELETE":
            del self.cards[cid]
            return {}

    def _dashboard(self, method, did, rest, j):
        if did not in self.dashboards:
            raise m.MetabaseError(f"dashboard {did} -> HTTP 404: Not found.")
        d = self.dashboards[did]
        if len(rest) >= 5 and rest[0] == "dashcard" and rest[4] == "query":  # a chart's result on this dashboard
            from evals.fake_metabase import pretend_result

            c = self.cards[int(rest[3])]
            sql = shapes.native_sql(c)
            names = columns_of(sql) if sql else [x["name"] for x in c.get("result_metadata") or []] or ["count"]
            if names is None:
                return {"status": "failed", "error": 'column "badcol" does not exist'}
            if self.slow:
                raise m.MetabaseError("POST query -> could not reach Metabase (ReadTimeout)")
            return pretend_result(names, j.get("parameters"))
        if rest and rest[0] == "params":  # filter values
            if rest[1] not in self.param_values:
                raise m.MetabaseError("no values")
            return {"values": [[v] for v in self.param_values[rest[1]]]}
        if rest and rest[0] == "copy":
            return self._copy(d, j)
        if method == "GET":
            return self._render(d)
        if method == "PUT":
            if "enable_embedding" in j:
                self.embedding_calls.append(("dashboard", did, j))
            self._put_layout(d, j)
            d.update({k: copy.deepcopy(v) for k, v in j.items() if k not in ("dashcards", "tabs", *EMBED_KEYS)})
            return {}
        if method == "DELETE":
            del self.dashboards[did]
            return {}

    def _put_layout(self, d, j):
        fk_error = "PUT /api/dashboard -> HTTP 500: FK_REPORT_DASHBOARDCARD_REF_DASHBOARD_TAB_ID"
        if "tabs" in j:
            d["tabs"] = copy.deepcopy(j["tabs"])
        elif "dashcards" in j and d.get("tabs"):
            raise m.MetabaseError(fk_error)  # real Metabase fails like this when tabs are left out
        if "dashcards" not in j:
            return
        valid_tabs = {t["id"] for t in d.get("tabs") or []}
        old = {x["id"]: x for x in d["dashcards"]}
        new = []
        for x in j["dashcards"]:
            x = {k: copy.deepcopy(v) for k, v in x.items() if k != "card"}
            if x.get("dashboard_tab_id") is not None and x["dashboard_tab_id"] not in valid_tabs:
                raise m.MetabaseError(fk_error)
            if x["id"] < 0:  # a re-added chart gets a fresh id
                x["id"] = self._new("dc")
            merged = dict(old.get(x["id"], {}), **x)
            merged.setdefault("dashboard_tab_id", None)
            if "tabs" in j and not j["tabs"]:  # like Metabase: no tabs left, so no card is on a tab
                merged["dashboard_tab_id"] = None
            new.append(merged)
        d["dashcards"] = new

    def _copy(self, d, j):
        if d.get("has_dq") and not j.get("is_deep_copy"):
            raise m.MetabaseError(
                f"POST /api/dashboard/{d['id']}/copy -> HTTP 400: You cannot do a shallow copy of this dashboard "
                "because it contains Dashboard Questions."
            )
        new = copy.deepcopy(d)
        new["id"] = self._new("id")
        new["name"] = j["name"]
        tab_map = {}
        for t in new.get("tabs") or []:
            tab_map[t["id"]] = t["id"] = self._new("id")
            t["dashboard_id"] = new["id"]
        for x in new["dashcards"]:
            x["id"] = self._new("dc")
            if x.get("dashboard_tab_id") in tab_map:
                x["dashboard_tab_id"] = tab_map[x["dashboard_tab_id"]]
            if j.get("is_deep_copy") and x.get("card_id") in self.cards:  # a deep copy has its own chart copies
                c = copy.deepcopy(self.cards[x["card_id"]])
                c["id"] = self._new("id")
                c["name"] = f"{c.get('name')} - Duplicate"  # as Metabase names a chart copy
                self.cards[c["id"]] = c
                x["card_id"] = c["id"]
        self.dashboards[new["id"]] = new
        return self._render(new)


def use(monkeypatch, fake):
    """Make the app talk to this fake for the rest of one test."""
    monkeypatch.setattr(m, "mb", fake)
    return fake


# ---- the standard sample: Alice owns dashboard 4 (charts 40, 41, 42), Bob owns dashboard 6 (chart 60)
def sales_metabase():
    return FakeMetabase(
        cards={
            40: card(40, "Total Revenue", "scalar"),
            41: card(41, "Monthly Revenue Trend", "bar", visualization_settings={"x": 1}),
            42: card(42, "Sales by Payment Mode", "pie"),
            60: card(60, "Marketing Spend", "bar"),
        },
        dashboards={
            4: {
                "id": 4,
                "name": "Sales Overview",
                "parameters": [{"slug": "city"}],
                "dashcards": [dashcard(1, 40), dashcard(2, 41), dashcard(3, 42), dashcard(4, None)],  # 4: a text box
            },
            6: {"id": 6, "name": "Marketing Overview", "parameters": [], "dashcards": [dashcard(9, 60)]},
        },
    )
