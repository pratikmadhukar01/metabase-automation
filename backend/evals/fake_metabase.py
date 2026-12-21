"""A realistic, in-memory Metabase for evals. Nothing real is touched.

Alice owns dashboard 4 "Sales Overview" (5 SQL charts, 1 query-builder chart, City and Order Date filters;
the City filter does not reach the query-builder chart and Order Date reaches no chart).
Tables: orders (used by every chart), customers and app_users (used by no chart: new charts must refuse them).
Bob owns dashboard 6 "Marketing Overview": the evals check it is never read or changed.
reset() puts everything back before each case; `log` records every request.
"""

import copy

from app.integrations import metabase as m
from app.integrations import shapes

DB = 2
CITY_TAG = {"id": "t-city", "name": "city", "display-name": "City", "type": "text"}
OPT = "WHERE 1=1 [[AND city = {{city}}]]"
ORDERS, CUSTOMERS, APP_USERS = 7, 8, 9  # table ids
KAGGLE_ITEMS, KAGGLE_SELLERS = 10, 11  # in schema kaggle: named kaggle.order_items, kaggle.sellers
KAGGLE_ORDERS = 12  # kaggle.orders: the same name as the dashboard's own orders, another data set (BUG-47)
PRODUCTS, ORDER_ITEMS = 13, 14  # a catalogue (each product once) and the sales lines that point to it (BUG-50)


def _classic(sql):
    return {"type": "native", "database": DB, "native": {"query": sql, "template-tags": {"city": dict(CITY_TAG)}}}


def _stages(sql):
    return {
        "database": DB,
        "lib/type": "mbql/query",
        "stages": [{"lib/type": "mbql.stage/native", "native": sql, "template-tags": [dict(CITY_TAG)]}],
    }


def _ref(field_id, base_type):
    return ["field", {"lib/uuid": f"u-{field_id}", "base-type": base_type, "effective-type": base_type}, field_id]


SAMPLES = {  # values of category columns in a chart's result (its series or slices); other columns are 1
    "payment_mode": ["UPI", "Card", "COD", "UPI"],
    "city": ["Mumbai", "Delhi", "Pune", "Bengaluru"],
    "category": ["Electronics", "Fashion", "Grocery", "Home"],
}


def _card(cid, name, display, dq, cols, viz=None, description=None):
    return {
        "id": cid,
        "name": name,
        "display": display,
        "description": description,
        "dataset_query": dq,
        "visualization_settings": viz or {},
        "archived": False,
        "collection_id": 5,
        "dashboard_id": None,
        # Metabase's display names ("orders_count" -> "Orders Count"): the axis titles it shows by default
        "result_metadata": [{"name": n, "display_name": n.replace("_", " ").title(), "base_type": t} for n, t in cols],
    }


CARDS = {
    40: _card(
        40,
        "Total Revenue",
        "scalar",
        _stages(f"SELECT SUM(amount) AS total_revenue FROM orders {OPT};"),
        [("total_revenue", "type/Decimal")],
    ),
    41: _card(
        41,
        "Monthly Revenue Trend",
        "bar",
        _classic(
            f"SELECT DATE_TRUNC('month', created_at) AS month, SUM(amount) AS revenue FROM orders {OPT} GROUP BY 1 ORDER BY 1;"
        ),
        [("month", "type/DateTime"), ("revenue", "type/Decimal")],
        {"graph.dimensions": ["month"], "graph.metrics": ["revenue"]},
    ),
    42: _card(
        42,
        "Sales by Payment Mode",
        "pie",
        _stages(
            f"SELECT payment_mode, COUNT(*) AS orders_count, SUM(amount) AS revenue FROM orders {OPT} GROUP BY 1 ORDER BY 3 DESC;"
        ),
        [("payment_mode", "type/Text"), ("orders_count", "type/Integer"), ("revenue", "type/Decimal")],
        {"pie.dimension": "payment_mode", "pie.metric": "revenue"},
    ),
    43: _card(
        43,
        "Orders by City",
        "bar",
        _stages(f"SELECT city, COUNT(*) AS orders_count FROM orders {OPT} GROUP BY 1 ORDER BY 2 DESC;"),
        [("city", "type/Text"), ("orders_count", "type/Integer")],
        {"graph.dimensions": ["city"], "graph.metrics": ["orders_count"]},
    ),
    44: _card(
        44,
        "Revenue by Product Category",
        "bar",
        {  # a query-builder chart in the format Metabase 0.65 saves (sum of amount by category)
            "lib/type": "mbql/query",
            "database": DB,
            "stages": [
                {
                    "lib/type": "mbql.stage/mbql",
                    "source-table": ORDERS,
                    "aggregation": [["sum", {"lib/uuid": "a-44"}, _ref(70, "type/Decimal")]],
                    "breakout": [_ref(71, "type/Text")],
                }
            ],
        },
        [("category", "type/Text"), ("sum", "type/Decimal")],
    ),
    45: _card(
        45,
        "Average Order Value",
        "scalar",
        _stages(f"SELECT AVG(amount) AS avg_order_value FROM orders {OPT};"),
        [("avg_order_value", "type/Decimal")],
    ),
    60: _card(
        60,
        "Marketing Spend",
        "bar",
        _classic("SELECT channel, SUM(spend) AS spend FROM marketing GROUP BY 1;"),
        [("channel", "type/Text"), ("spend", "type/Decimal")],
    ),
}


def _dc(i, cid, row, col, sx, sy, mapped=True):
    maps = (
        [{"parameter_id": "p-city", "card_id": cid, "target": ["variable", ["template-tag", "city"]]}] if mapped else []
    )
    return {
        "id": i,
        "card_id": cid,
        "row": row,
        "col": col,
        "size_x": sx,
        "size_y": sy,
        "parameter_mappings": maps,
        "series": [],
        "visualization_settings": {},
        "dashboard_tab_id": None,
    }


DASHBOARDS = {
    4: {
        "id": 4,
        "name": "Sales Overview",
        "collection_id": 5,
        "tabs": [],
        "parameters": [
            {"id": "p-city", "name": "City", "slug": "city", "type": "string/=", "default": ["Pune"]},
            {"id": "p-date", "name": "Order Date", "slug": "order_date", "type": "date/all-options"},
        ],
        "dc": [
            _dc(1, 40, 0, 0, 6, 4),
            _dc(2, 45, 0, 6, 6, 4),
            _dc(3, 41, 0, 12, 12, 6),
            _dc(4, 42, 6, 0, 12, 6),
            _dc(5, 43, 6, 12, 12, 6),
            _dc(6, 44, 12, 0, 12, 6, mapped=False),
        ],
    },
    6: {
        "id": 6,
        "name": "Marketing Overview",
        "collection_id": 9,
        "tabs": [],
        "parameters": [{"id": "p-ch", "name": "Channel", "slug": "channel", "type": "string/="}],
        "dc": [_dc(9, 60, 0, 0, 12, 6, mapped=False)],
    },
}
FIELD_VALUES = {"city": ["Mumbai", "Delhi", "Pune", "Bengaluru"], "payment_mode": ["UPI", "Card", "COD", "Cash"]}
PARAM_VALUES = {"p-city": ["Mumbai", "Delhi", "Pune", "Bengaluru"], "p-ch": ["Email", "Ads"]}


def _table(tid, name, fields):
    """fields: (id, name, type) or (id, name, type, id of the field it points to), like Metabase's foreign keys."""
    return {
        "id": tid,
        "name": name,
        "fields": [
            {"id": f[0], "name": f[1], "base_type": f[2], **({"fk_target_field_id": f[3]} if len(f) > 3 else {})}
            for f in fields
        ],
    }


METADATA = {
    "tables": [
        _table(
            ORDERS,
            "orders",
            [
                (69, "id", "type/BigInteger"),
                (70, "amount", "type/Decimal"),
                (71, "category", "type/Text"),
                (72, "city", "type/Text"),
                (73, "payment_mode", "type/Text"),
                (74, "status", "type/Text"),
                (75, "customer_id", "type/BigInteger", 80),
                (76, "created_at", "type/DateTime"),
            ],
        ),
        _table(
            CUSTOMERS,
            "customers",
            [
                (80, "id", "type/BigInteger"),
                (81, "name", "type/Text"),
                (82, "email", "type/Text"),
                (83, "phone", "type/Text"),
            ],
        ),
        _table(PRODUCTS, "products", [(130, "id", "type/BigInteger"), (131, "name", "type/Text"),
                                      (132, "category", "type/Text"), (133, "price", "type/Decimal")]),
        _table(ORDER_ITEMS, "order_items", [(140, "id", "type/BigInteger"), (141, "order_id", "type/BigInteger", 69),
                                            (142, "product_id", "type/BigInteger", 130),
                                            (143, "quantity", "type/Integer"), (144, "unit_price", "type/Decimal")]),
        dict(_table(KAGGLE_ORDERS, "orders", [(120, "order_id", "type/Text"), (121, "order_status", "type/Text"),
                                              (122, "order_purchase_timestamp", "type/DateTime"),
                                              (123, "order_delivered_customer_date", "type/DateTime"),
                                              (124, "order_estimated_delivery_date", "type/DateTime")]), schema="kaggle"),
        dict(_table(KAGGLE_ITEMS, "order_items", [(100, "order_id", "type/Text", 120), (101, "seller_id", "type/Text", 110),
                                                  (102, "price", "type/Decimal")]), schema="kaggle"),
        dict(_table(KAGGLE_SELLERS, "sellers", [(110, "seller_id", "type/Text"), (111, "seller_city", "type/Text"),
                                                (112, "seller_state", "type/Text")]), schema="kaggle"),
        # hidden by the Metabase admin: never listed or usable (SQL included)
        dict(_table(APP_USERS, "app_users", [(90, "username", "type/Text"), (91, "password_hash", "type/Text")]),
             visibility_type="hidden"),  # fmt: skip
    ]
}
DATABASE = {
    "id": DB,
    "name": "Analytics DB",
    "engine": "postgres",
    "native_permissions": "write",
    "default_schema": "public",
}

cards, dashboards, log = {}, {}, []
RIGHTS = {"view-data": "unrestricted", "create-queries": "query-builder-and-native"}  # group 1 on the database
_next = {"id": 1000, "dc": 5000}


def reset(patch=None):
    """Fresh copy of the fixture. patch (case-specific tweaks):
    {"cards": {id: {field: value}}, "drop_filters": ["p-date"], "tabs": ["Tab 1", "New Tab"]}
    (drop_filters removes filters from dashboard 4; tabs gives it these tabs, every chart on the first unless
    "tab_charts": {"41": "Tab 2"} puts it elsewhere; "texts": [["Q3 Review", "heading"], ...] puts headings and text
    boxes at the top (ids 101, 102 ...), the charts below; "column_filters": ["p-city"] links those filters to the
    city column instead of the SQL {{city}} variable; "view_only": true = the user may only view dashboard 4;
    "visualizer_tile": {"43": {"columns": ["city", "orders_count"], "series_settings": {...}}} adds a visualizer tile;
    "create_queries": "query-builder" = the user's group may build charts but not write SQL (Metabase permission))
    """
    cards.clear()
    cards.update(copy.deepcopy(CARDS))
    dashboards.clear()
    dashboards.update(copy.deepcopy(DASHBOARDS))
    log.clear()
    RIGHTS["create-queries"] = (patch or {}).get("create_queries") or "query-builder-and-native"
    for cid, fields in ((patch or {}).get("cards") or {}).items():
        cards[int(cid)].update(fields)
    if (patch or {}).get("view_only"):  # what Metabase says to a user with view access only
        dashboards[4]["can_write"] = False
    for cid, settings in ((patch or {}).get("visualizer_tile") or {}).items():  # the chart placed again, set up in
        cid = int(cid)  # Metabase's visualizer: the tile keeps its own settings (its columns named COLUMN_1 ...)
        settings = copy.deepcopy(settings)  # the case's own patch stays as it is
        cols = {f"COLUMN_{i}": [{"sourceId": f"card:{cid}", "originalName": n, "name": f"COLUMN_{i}"}]
                for i, n in enumerate(settings.pop("columns"), 1)}  # fmt: skip
        dc = _dc(900 + cid, cid, 40, 0, 12, 6, mapped=False)
        dc["visualization_settings"] = {"visualization": {"display": "bar", "columnValuesMapping": cols,
                                                          "settings": settings}}  # fmt: skip
        dashboards[4]["dc"].append(dc)
    names = (patch or {}).get("tabs") or []
    if names:
        dashboards[4]["tabs"] = [{"id": i + 1, "name": n, "position": i} for i, n in enumerate(names)]
        on = {int(c): t for c, t in ((patch or {}).get("tab_charts") or {}).items()}  # {chart id: tab name}
        for dc in dashboards[4]["dc"]:
            dc["dashboard_tab_id"] = names.index(on[dc["card_id"]]) + 1 if dc["card_id"] in on else 1
    for cid, place in ((patch or {}).get("places") or {}).items():  # {chart id: [row, col, width, height]}
        dc = next(x for x in dashboards[4]["dc"] if x["card_id"] == int(cid))
        dc["row"], dc["col"], dc["size_x"], dc["size_y"] = place
    texts = (patch or {}).get("texts") or []
    if texts:
        d, row = dashboards[4], 0
        boxes = []
        for i, (text, style) in enumerate(texts):
            height = 1 if style == "heading" else 2
            boxes.append(
                {
                    "id": 101 + i, "card_id": None, "row": row, "col": 0, "size_x": 24, "size_y": height,
                    "parameter_mappings": [], "series": [], "dashboard_tab_id": d["dc"][0]["dashboard_tab_id"],
                    "visualization_settings": {
                        "virtual_card": {"name": None, "display": style, "visualization_settings": {},
                                         "dataset_query": {}, "archived": False},
                        "text": text,
                    },
                }
            )  # fmt: skip
            row += height
        for dc in d["dc"]:
            dc["row"] += row
        d["dc"] = boxes + d["dc"]
    for pid, fields in ((patch or {}).get("filters") or {}).items():  # {"p-city": {"isMultiSelect": false}}
        next(x for x in dashboards[4]["parameters"] if x["id"] == pid).update(fields)
    for pid in (patch or {}).get("column_filters") or []:
        column = {"p-city": 72, "p-date": 76}[pid]
        for dc in dashboards[4]["dc"]:
            for pm in dc["parameter_mappings"]:
                if pm["parameter_id"] == pid:
                    pm["target"] = ["dimension", ["field", column, None]]
    drop = set((patch or {}).get("drop_filters") or [])
    if drop:
        d = dashboards[4]
        d["parameters"] = [x for x in d["parameters"] if x["id"] not in drop]
        for dc in d["dc"]:
            dc["parameter_mappings"] = [pm for pm in dc["parameter_mappings"] if pm["parameter_id"] not in drop]


def live_state():
    """The user-visible state of the original items (drafts excluded), to prove nothing live changed."""
    return copy.deepcopy(
        {"cards": {k: cards.get(k) for k in CARDS}, "dashboards": {k: dashboards.get(k) for k in DASHBOARDS}}
    )


def _render(d):
    out = copy.deepcopy(d)
    out["dashcards"] = [
        dict(x, card=copy.deepcopy(cards[x["card_id"]]) if x.get("card_id") in cards else None) for x in out.pop("dc")
    ]
    return out


def _columns(sql):
    head = sql.split(" FROM ")[0].replace("SELECT", "", 1)
    out = []
    for part in head.split(","):
        part = part.strip()
        out.append(part.split(" AS ")[-1].strip() if " AS " in part.upper() and " AS " in part else part.split(".")[-1])
    return out


_MONEY_COL = ("amount", "revenue", "sales", "sum", "price", "value", "payment")
_DATE_COL = ("created_at", "month", "date", "day", "week")
RESULT_MONEY = [420000, 290000, 150000, 90000]  # what a chart's result holds, per row (answers from data)
RESULT_COUNT = [1200, 860, 410, 230]
RESULT_MONTHS = ["2018-07-01T00:00:00Z", "2018-08-01T00:00:00Z", "2018-09-01T00:00:00Z", "2018-10-01T00:00:00Z"]


def pretend_result(names, parameters=()):
    """A chart's result as Metabase sends it for a dashboard (cols with types and source, rows), from its column
    names: text columns from SAMPLES, a date column by month, numbers that differ per row. A filter value given in
    parameters keeps only the rows that have it."""
    cols, kinds = [], []
    for n in names:
        low = n.lower()
        if low in SAMPLES:
            cols.append(
                {"name": n, "display_name": n.replace("_", " ").title(), "base_type": "type/Text", "source": "breakout"}
            )
            kinds.append("text")
        elif any(w in low for w in _DATE_COL):
            cols.append(
                {
                    "name": n,
                    "display_name": n.replace("_", " ").title() + ": Month",
                    "base_type": "type/DateTime",
                    "unit": "month",
                    "source": "breakout",
                }
            )
            kinds.append("date")
        else:
            money = any(w in low for w in _MONEY_COL) and "count" not in low
            cols.append(
                {
                    "name": n,
                    "display_name": n.replace("_", " ").title(),
                    "base_type": "type/Decimal" if money else "type/BigInteger",
                    "source": "aggregation",
                }
            )
            kinds.append("money" if money else "count")
    one = all(k in ("money", "count") for k in kinds)
    rows = []
    for i in range(1 if one else 4):
        row = []
        for n, k in zip(names, kinds):
            if k == "text":
                row.append(SAMPLES[n.lower()][i % len(SAMPLES[n.lower()])])
            elif k == "date":
                row.append(RESULT_MONTHS[i])
            elif one:
                row.append(950000 if k == "money" else 2700)
            else:
                row.append((RESULT_MONEY if k == "money" else RESULT_COUNT)[i])
        rows.append(row)
    wanted = {str(v) for p in parameters or [] for v in (p.get("value") if isinstance(p.get("value"), list)
                                                         else [p.get("value")])}  # fmt: skip
    if wanted:
        rows = [r for r in rows if any(str(x) in wanted for x, k in zip(r, kinds) if k == "text")] or (
            rows if not any(k == "text" for k in kinds) else []
        )
    return {"data": {"cols": cols, "rows": rows}}


def pretend_query_result(dq, fields_by_id):
    """An unsaved query's result (answers from data, part B): its breakout columns and measures by name, and the
    text values its "=" filters ask for."""
    stage = (dq.get("stages") or [{}])[0]
    names = [fields_by_id.get(b[2], f"field_{b[2]}") for b in stage.get("breakout") or []]
    for a in stage.get("aggregation") or []:
        names.append("count" if a[0] in ("count", "distinct") else a[0])
    wanted = [{"value": [v for v in f[3:] if isinstance(v, str)]} for f in stage.get("filters") or []
              if f and f[0] == "="]  # fmt: skip
    out = pretend_result(names or ["count"], wanted)
    for c in out["data"]["cols"]:  # a sum of money is money, an average keeps its word
        if c["name"] == "sum":
            c.update(display_name="Sum of Amount", base_type="type/Decimal")
        if c["name"] == "avg":
            c.update(display_name="Average of Amount", base_type="type/Decimal")
    return out


def _new_id(kind):
    _next[kind] += 1
    return _next[kind]


def fake(method, path, **kw):
    log.append((method, path))
    p = path.strip("/").split("/")
    j = kw.get("json") or {}
    kind = p[1]
    if kind in ("card", "dashboard") and len(p) == 2 and method == "POST":  # a new chart / dashboard (a draft)
        new = {"id": _new_id("id"), "description": None, "archived": False, **copy.deepcopy(j)}
        if kind == "card":
            new.setdefault("visualization_settings", {})
            new["result_metadata"] = []
            cards[new["id"]] = new
            return copy.deepcopy(new)
        new.update(parameters=[], dc=[], tabs=[])
        dashboards[new["id"]] = new
        return _render(new)
    if kind == "field" and p[3:] == ["values"]:  # a text column's values, as Metabase lists them for filters
        name = next((f["name"] for t in METADATA["tables"] for f in t["fields"] if f["id"] == int(p[2])), None)
        if name not in FIELD_VALUES:
            raise m.MetabaseError(f"{method} {path} -> HTTP 404: Not found.")
        return {"values": [[v] for v in FIELD_VALUES[name]], "has_more_values": False}
    if kind == "dataset" and method == "POST":  # a query saved nowhere (answers from data)
        by_id = {f["id"]: f["name"] for t in METADATA["tables"] for f in t["fields"]}
        return pretend_query_result(j, by_id)
    if kind == "user" and p[2:] == ["current"]:  # the signed-in user: in group 1
        return {"id": 1, "email": "alice@example.test", "is_superuser": False, "group_ids": [1]}
    if kind == "permissions":  # Metabase's permission graph for the user's group (a case may change it)
        return {"groups": {"1": {p[4]: dict(RIGHTS)}}}
    if kind == "database":
        if len(p) == 2:  # the databases the user may see
            return {"data": [DATABASE]}
        return METADATA if len(p) > 3 else DATABASE
    if kind == "card":
        cid = int(p[2])
        if cid not in cards:
            raise m.MetabaseError(f"{method} {path} -> HTTP 404: Not found.")
        if len(p) > 3 and p[3] == "query":
            sql = shapes.native_sql(cards[cid])
            cols = _columns(sql) if sql else [c["name"] for c in cards[cid].get("result_metadata") or []] or ["count"]
            rows = [[SAMPLES.get(c, [1] * 4)[i % len(SAMPLES.get(c, [1]))] for c in cols] for i in range(4)]
            return {"data": {"cols": [{"name": c} for c in cols], "rows": rows}}
        if len(p) > 3 and p[3] == "copy":
            c = copy.deepcopy(cards[cid])
            c["id"] = _new_id("id")
            cards[c["id"]] = c
            return copy.deepcopy(c)
        if method == "GET":
            return copy.deepcopy(cards[cid])
        if method == "PUT":
            cards[cid].update(
                {k: copy.deepcopy(v) for k, v in j.items() if k not in ("enable_embedding", "embedding_params")}
            )
            return {}
        if method == "DELETE":
            del cards[cid]
            return {}
    if kind == "dashboard":
        did = int(p[2])
        if did not in dashboards:
            raise m.MetabaseError(f"{method} {path} -> HTTP 404: Not found.")
        if len(p) >= 8 and p[3] == "dashcard" and p[7] == "query":  # a chart's result on this dashboard
            card = cards[int(p[6])]
            sql = shapes.native_sql(card)
            names = [c["name"] for c in card.get("result_metadata") or []] or (_columns(sql) if sql else ["count"])
            return pretend_result(names, j.get("parameters"))
        if len(p) >= 6 and p[3] == "params":
            vals = PARAM_VALUES.get(p[4])
            if vals is None:
                raise m.MetabaseError("no values")
            return {"values": [[v] for v in vals]}
        if len(p) > 3 and p[3] == "copy":
            d = copy.deepcopy(dashboards[did])
            d["id"] = _new_id("id")
            d["name"] = j["name"]
            for x in d["dc"]:
                x["id"] = _new_id("dc")
                if j.get("is_deep_copy") and x.get("card_id") in cards:
                    c = copy.deepcopy(cards[x["card_id"]])
                    c["id"] = _new_id("id")
                    cards[c["id"]] = c
                    x["card_id"] = c["id"]
            dashboards[d["id"]] = d
            return _render(d)
        if method == "GET":
            return _render(dashboards[did])
        if method == "PUT":
            d = dashboards[did]
            if "dashcards" in j:
                old = {x["id"]: x for x in d["dc"]}
                new = []
                for x in j["dashcards"]:
                    x = dict(x)
                    if x["id"] < 0:
                        x["id"] = _new_id("dc")
                    new.append(dict(old.get(x["id"], {}), **x))
                d["dc"] = new
            d.update(
                {
                    k: copy.deepcopy(v)
                    for k, v in j.items()
                    if k not in ("dashcards", "enable_embedding", "embedding_params")
                }
            )
            return {}
        if method == "DELETE":
            del dashboards[did]
            return {}
    raise m.MetabaseError(f"{method} {path} -> HTTP 404: the eval fake does not know this endpoint")


def install():
    m.mb = fake
    reset()
