"""The fake Sales dashboard 4 most tests use (charts 41, 42 SQL; 50 query builder "Avg by city"). conftest.py makes
the mb fixture available to every test file."""

import copy

import pytest

from app.integrations import mbql
from tests import fakes

FIELDS = [
    {"id": 72, "name": "id", "base_type": "type/Integer"},
    {"id": 73, "name": "city", "base_type": "type/Text"},
    {"id": 74, "name": "payment_mode", "base_type": "type/Text"},
    {"id": 75, "name": "amount", "base_type": "type/Decimal"},
    {"id": 76, "name": "created_at", "base_type": "type/Date"},
]
SQL = "SELECT SUM(amount) AS revenue FROM orders WHERE 1=1 [[AND city = {{city}}]]"
CITY_TAG = {"city": {"name": "city", "id": "t1", "type": "text", "display-name": "City"}}
QB = mbql.build(mbql.check({"metric": "avg", "column": "amount", "group_by": ["city"]}, FIELDS), 9, 2, FIELDS)
COUNT = {"metric": "count", "group_by": ["payment_mode"]}


def sql_card(cid, name, tags=None):
    dq = {"type": "native", "database": 2, "native": {"query": SQL, "template-tags": copy.deepcopy(tags or {})}}
    return fakes.card(cid, name, "scalar", dataset_query=dq)


@pytest.fixture
def mb(monkeypatch):
    cards = {
        41: sql_card(41, "Revenue", CITY_TAG),
        42: sql_card(42, "Revenue (no variable)"),
        50: fakes.card(50, "Avg by city", "bar", dataset_query=copy.deepcopy(QB)),
    }
    dashboards = {
        4: {
            "id": 4,
            "name": "Sales",
            "collection_id": 5,
            "parameters": [{"id": "pcity", "name": "City", "slug": "city", "type": "string/=", "sectionId": "string"}],
            "dashcards": [fakes.dashcard(i, cid, row=(i - 1) * 4) for i, cid in ((1, 41), (2, 42), (3, 50))],
        },
        6: {"id": 6, "name": "Other", "parameters": [], "dashcards": []},
    }
    metadata = {"tables": [{"id": 9, "name": "orders", "fields": FIELDS}]}
    return fakes.use(monkeypatch, fakes.FakeMetabase(cards, dashboards, metadata=metadata))
