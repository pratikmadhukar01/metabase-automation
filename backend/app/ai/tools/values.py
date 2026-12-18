"""Filter values checked against the real data (live fix re-test: "only credit card orders" became payment_mode =
"card" while the data says "Card", so the new chart was empty)."""

from typing import Any

from app.core.types import JsonDict
from app.integrations import mbql
from app.integrations import metabase as m


def match_values(spec: JsonDict, fields: list[JsonDict]) -> str | None:
    """Fixes the case of = and != values of the table's own text columns to the real values (in place). An error when a
    value is not among a column's values and Metabase lists all of them; None when fine or unknown."""
    by_name = {str(f.get("name", "")).lower(): f for f in fields}
    for flt in spec.get("filters") or []:
        f = by_name.get(str(flt.get("column", "")).lower())
        if not f or flt.get("op") not in ("=", "!=") or mbql.kind_of(f) != "text" or not f.get("id"):
            continue
        got = m.field_values(f["id"])
        if not got:
            continue
        real, more = got
        lower = {v.lower(): v for v in real}
        fixed: list[Any] = []
        for v in flt.get("values") or []:
            s = str(v)
            if s in real or s.lower() in lower:
                fixed.append(lower.get(s.lower(), s))
            elif more:
                fixed.append(v)  # not all values are listed: it may still be there
            else:
                shown = ", ".join(real[:20]) + (" ..." if len(real) > 20 else "")
                return f'"{s}" is not a value of {f["name"]}. Its values are: {shown}. Use the one the user means.'
        flt["values"] = fixed
    return None
