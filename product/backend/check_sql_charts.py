"""Read-only check: can the assistant read the SQL of each chart on a dashboard?  Usage: python check_sql_charts.py 4"""

import sys

import metabase as m
import sqlcheck
import tools

dash_id = int(sys.argv[1]) if len(sys.argv) > 1 else 4
for dc in m.get_dashboard(dash_id).get("dashcards", []):
    cid = (dc.get("card") or {}).get("id")
    if not cid:
        continue
    card = m.get_card(cid)
    sql = tools.native_sql(card)
    shape = "classic" if (card.get("dataset_query") or {}).get("type") else "stages"
    print(
        f"chart {cid} {card.get('name')!r}: "
        + (
            "SQL chart, shape="
            + shape
            + ", variables="
            + str(sorted(sqlcheck.tags_in(sql)))
            + ", tables="
            + str(sorted(sqlcheck.tables_in(sql)))
            if sql
            else "query-builder chart (SQL edit not supported yet)"
        )
    )
