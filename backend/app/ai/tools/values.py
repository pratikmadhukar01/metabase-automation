"""Filter values checked against the real data (live fix re-test: "only credit card orders" became payment_mode =
"card" while the data says "Card", so the new chart was empty)."""

import unicodedata
from typing import Any

from app.core.types import JsonDict
from app.integrations import mbql
from app.integrations import metabase as m


def _bare(text: Any) -> str:
    """A value as typed by anyone: no accents, case or extra spaces ("sao paulo" is "São Paulo")."""
    flat = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return " ".join(flat.lower().split())


def match_values(spec: JsonDict, fields: list[JsonDict], ctx: Any = None) -> str | None:
    """Fixes the case of = and != values of the table's own text columns to the real values (in place). An error when a
    value is not among a column's values and Metabase lists all of them; None when fine or unknown.
    BUG-110 (live): "only for São Paulo" (not in that data) was told "use the one the user means" and became Mumbai.
    A value that is not there is said to be missing; once one was missing this turn, a value the user never said
    cannot stand in for it."""
    missing: set[str] = getattr(ctx, "missing_values", set()) if ctx is not None else set()
    said = _bare(f"{getattr(ctx, 'said', '')} {getattr(ctx, 'earlier', '')}") if ctx is not None else ""
    by_name = {str(f.get("name", "")).lower(): f for f in fields}
    for flt in spec.get("filters") or []:
        f = by_name.get(str(flt.get("column", "")).lower())
        if not f or flt.get("op") not in ("=", "!=") or mbql.kind_of(f) != "text" or not f.get("id"):
            continue
        got = m.field_values(f["id"])
        if not got:
            continue
        real, more = got
        lower = {_bare(v): v for v in real}
        fixed: list[Any] = []
        for v in flt.get("values") or []:
            s = str(v)
            if missing and said and _bare(s) not in said:
                return (f'The user asked for {", ".join(sorted(missing))}, which is not in this data. Never use '
                        f'"{s}" or any other value instead: tell the user it is not there.')  # fmt: skip
            if s in real or _bare(s) in lower:
                fixed.append(lower.get(_bare(s), s))
            elif more:
                fixed.append(v)  # not all values are listed: it may still be there
            else:
                if ctx is not None:
                    ctx.missing_values = missing | {f'"{s}"'}
                shown = ", ".join(real[:20]) + (" ..." if len(real) > 20 else "")
                label = str(f.get("display_name") or f["name"]).replace("_", " ").lower()
                return (f'"{s}" is not a {label} in this data (it has {shown}). Tell the user it is not there; never '
                        "use another value instead (only the same one spelled differently).")  # fmt: skip
        flt["values"] = fixed
    return None
