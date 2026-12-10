"""One-time copy of the old SQLite app.db (and the old backups/ folder) into the new database (DATABASE_URL).

    python -m scripts.import_sqlite           copies app.db -> DATABASE_URL
    python -m scripts.import_sqlite old.db     another file

Refuses to run if the new database already has users, so it can never copy twice. app.db itself is only read.
"""

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, insert, select, text

from app.core import config
from app.db import tables as db
from app.db.store import PROPOSAL_FIELDS, Store, _dt

src = Path(sys.argv[1] if len(sys.argv) > 1 else "app.db")
if not src.exists():
    sys.exit(f"{src} not found.")
store = Store(config.DATABASE_URL)
with store.engine.connect() as c:
    if c.execute(select(func.count()).select_from(db.users)).scalar():
        sys.exit("The new database already has users. Nothing copied (this script only runs once).")

old = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
old.row_factory = sqlite3.Row
rows = lambda sql: [dict(r) for r in old.execute(sql)]  # noqa: E731

counts = {}
with store.engine.begin() as c:
    users = rows("SELECT * FROM users ORDER BY id")
    for u in users:
        c.execute(
            insert(db.users).values(
                id=u["id"], username=u["username"], password_hash=u["password_hash"], created_at=_dt(u["created_at"])
            )
        )
    counts["users"] = len(users)

    dashes = rows("SELECT * FROM user_dashboards")
    for d in dashes:
        c.execute(
            insert(db.user_dashboards).values(
                user_id=d["user_id"], metabase_dashboard_id=d["metabase_dashboard_id"], name=d["name"], created_at=_dt()
            )
        )
    counts["user_dashboards"] = len(dashes)

    props = rows("SELECT * FROM change_proposals ORDER BY created_at")
    for p in props:
        args = json.loads(p["tool_args"])
        c.execute(
            insert(db.change_proposals).values(
                id=p["id"],
                user_id=p["user_id"],
                metabase_dashboard_id=p["metabase_dashboard_id"],
                chart_id=p["chart_id"],
                kind=args.get("kind") or "chart",
                field=args["field"],
                request_text=p["request_text"],
                details={k: args.get(k) for k in PROPOSAL_FIELDS},
                before_state=json.loads(p["before_state"]) if p["before_state"] else None,
                draft_id=p["draft_id"],
                status=p["status"],
                created_at=_dt(p["created_at"]),
                decided_at=_dt(p["decided_at"]) if p["decided_at"] else None,
            )
        )
    counts["change_proposals"] = len(props)

    msgs = rows("SELECT * FROM chat_messages ORDER BY id")
    for msg in msgs:
        c.execute(
            insert(db.chat_messages).values(
                user_id=msg["user_id"],
                metabase_dashboard_id=msg["metabase_dashboard_id"],
                role=msg["role"],
                content=msg["content"],
                created_at=_dt(msg["created_at"]),
            )
        )
    counts["chat_messages"] = len(msgs)

    files = sorted(Path("backups").glob("*.json")) if Path("backups").is_dir() else []
    for f in files:  # old backup files: name_<id>_<YYYYmmdd>_<HHMMSS>.json
        parts = f.stem.rsplit("_", 2)
        try:
            when = datetime.strptime(parts[1] + parts[2], "%Y%m%d%H%M%S").astimezone(timezone.utc)
        except (IndexError, ValueError):
            when = _dt()
        c.execute(
            insert(db.backups).values(
                proposal_id="from-file", name=parts[0], created_at=when, state=json.loads(f.read_text(encoding="utf-8"))
            )
        )
    counts["backups (from files)"] = len(files)

    if c.dialect.name == "postgresql":  # ids were copied as they were; move the counters past them
        c.execute(
            text("SELECT setval(pg_get_serial_sequence('users', 'id'), COALESCE((SELECT MAX(id) FROM users), 1))")
        )

for k, v in counts.items():
    print(f"{k:<22} {v}")
print("Done. app.db and backups/ were not changed; delete them yourself once you are happy.")
