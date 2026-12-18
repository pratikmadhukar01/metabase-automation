"""Filter values checked against the column's real values (live: "card" for "Card" made an empty chart)."""

from app.ai.tools import values
from app.integrations import metabase as m

FIELDS = [{"id": 73, "name": "payment_mode", "base_type": "type/Text"},
          {"id": 75, "name": "amount", "base_type": "type/Decimal"}]  # fmt: skip


def spec(*vals, op="="):
    return {
        "metric": "sum",
        "column": "amount",
        "filters": [{"column": "payment_mode", "op": op, "values": list(vals)}],
    }


def test_the_case_is_fixed_to_the_real_value(monkeypatch):
    monkeypatch.setattr(m, "field_values", lambda fid: (["COD", "Card", "UPI"], False))
    s = spec("card", "upi")
    assert values.match_values(s, FIELDS) is None and s["filters"][0]["values"] == ["Card", "UPI"]


def test_a_value_not_in_the_data_is_refused_with_the_real_ones(monkeypatch):
    monkeypatch.setattr(m, "field_values", lambda fid: (["COD", "Card", "UPI"], False))
    err = values.match_values(spec("credit_card"), FIELDS)
    assert err and "COD, Card, UPI" in err


def test_unknown_or_partial_lists_leave_the_value_alone(monkeypatch):
    monkeypatch.setattr(m, "field_values", lambda fid: (["COD"], True))  # more values than listed
    s = spec("Card")
    assert values.match_values(s, FIELDS) is None and s["filters"][0]["values"] == ["Card"]
    monkeypatch.setattr(m, "field_values", lambda fid: None)  # no list kept
    assert values.match_values(spec("anything"), FIELDS) is None
