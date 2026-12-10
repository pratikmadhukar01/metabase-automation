"""The app's own database (users, who owns which dashboard, proposals, chat history).

Uses sqlite3 from the standard library for now. The tables match the schema in the project doc,
so moving to Postgres later means replacing this one file.
"""
import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS user_dashboards (
    user_id INTEGER NOT NULL REFERENCES users(id),
    metabase_dashboard_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (user_id, metabase_dashboard_id)
);
CREATE TABLE IF NOT EXISTS change_proposals (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    metabase_dashboard_id INTEGER NOT NULL,
    chart_id INTEGER NOT NULL,
    request_text TEXT,
    tool_name TEXT NOT NULL,
    tool_args TEXT NOT NULL,
    before_state TEXT,
    draft_id INTEGER,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    metabase_dashboard_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


def _to_proposal(row):
    if row is None:
        return None
    args = json.loads(row["tool_args"])
    return {
        "id": row["id"], "user_id": row["user_id"], "dashboard_id": row["metabase_dashboard_id"],
        "chart_id": row["chart_id"], "request_text": row["request_text"],
        "field": args["field"], "old": args["old"], "new": args["new"], "chart_name": args.get("chart_name"),
        "kind": args.get("kind", "chart"), "param_id": args.get("param_id"), "new_default": args.get("new_default"),
        "warnings": args.get("warnings") or [],
        "layout_action": args.get("layout_action"), "old_sig": args.get("old_sig"),
        "new_title": args.get("new_title"), "new_display": args.get("new_display"),
        "new_card_id": args.get("new_card_id"), "new_dashboard_id": args.get("new_dashboard_id"),
        "explain": args.get("explain"), "new_sql": args.get("new_sql"), "draft_deep": args.get("draft_deep"),
        "before_state": json.loads(row["before_state"]) if row["before_state"] else None,
        "draft_id": row["draft_id"], "status": row["status"],
        "created_at": row["created_at"], "decided_at": row["decided_at"],
    }


class Store:
    def __init__(self, path="app.db"):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.lock = threading.RLock()
        with self.lock:
            self.db.executescript(SCHEMA)

    def _run(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def _all(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    # ---- users and ownership ----
    def create_user(self, username, password_hash):
        return self._run("INSERT INTO users(username, password_hash, created_at) VALUES (?,?,?)",
                         (username, password_hash, time.time())).lastrowid

    def set_password(self, user_id, password_hash):
        self._run("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))

    def get_user_by_name(self, username):
        rows = self._all("SELECT * FROM users WHERE username = ?", (username,))
        return dict(rows[0]) if rows else None

    def get_user(self, user_id):
        rows = self._all("SELECT * FROM users WHERE id = ?", (user_id,))
        return dict(rows[0]) if rows else None

    def add_dashboard(self, user_id, dashboard_id, name):
        self._run("INSERT OR REPLACE INTO user_dashboards VALUES (?,?,?)", (user_id, dashboard_id, name))

    def user_dashboards(self, user_id):
        rows = self._all("SELECT metabase_dashboard_id AS id, name FROM user_dashboards WHERE user_id = ? ORDER BY name",
                         (user_id,))
        return [dict(r) for r in rows]

    def owns_dashboard(self, user_id, dashboard_id):
        return bool(self._all("SELECT 1 FROM user_dashboards WHERE user_id = ? AND metabase_dashboard_id = ?",
                              (user_id, dashboard_id)))

    def remove_dashboard(self, user_id, dashboard_id):
        self._run("DELETE FROM user_dashboards WHERE user_id = ? AND metabase_dashboard_id = ?", (user_id, dashboard_id))

    # ---- proposals ----
    def save_proposal(self, p):
        args = {"field": p["field"], "old": p["old"], "new": p["new"], "chart_name": p.get("chart_name"),
                "kind": p.get("kind", "chart"), "param_id": p.get("param_id"), "new_default": p.get("new_default"),
                "warnings": p.get("warnings") or [],
                "layout_action": p.get("layout_action"), "old_sig": p.get("old_sig"),
                "new_title": p.get("new_title"), "new_display": p.get("new_display"),
                "new_card_id": p.get("new_card_id"), "new_dashboard_id": p.get("new_dashboard_id"),
                "explain": p.get("explain"), "new_sql": p.get("new_sql"), "draft_deep": p.get("draft_deep")}
        self._run(
            "INSERT INTO change_proposals(id,user_id,metabase_dashboard_id,chart_id,request_text,tool_name,tool_args,"
            "before_state,draft_id,status,created_at,decided_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (p["id"], p["user_id"], p["dashboard_id"], p["chart_id"], p.get("request_text"), "update_chart_field",
             json.dumps(args), json.dumps(p["before_state"]) if p.get("before_state") else None,
             p.get("draft_id"), p["status"], p.get("created_at", time.time()), p.get("decided_at")))

    def update_proposal(self, p):
        self._run("UPDATE change_proposals SET before_state=?, draft_id=?, status=?, decided_at=? WHERE id=?",
                  (json.dumps(p["before_state"]) if p.get("before_state") else None,
                   p.get("draft_id"), p["status"], p.get("decided_at"), p["id"]))

    def get_proposal(self, proposal_id):
        rows = self._all("SELECT * FROM change_proposals WHERE id = ?", (proposal_id,))
        return _to_proposal(rows[0]) if rows else None

    def pending_for(self, user_id, dashboard_id):
        rows = self._all("SELECT * FROM change_proposals WHERE user_id=? AND metabase_dashboard_id=? AND status='pending'",
                         (user_id, dashboard_id))
        return [_to_proposal(r) for r in rows]

    def pending_older_than(self, cutoff):
        rows = self._all("SELECT * FROM change_proposals WHERE status='pending' AND created_at < ?", (cutoff,))
        return [_to_proposal(r) for r in rows]

    def pending_draft_ids(self, user_id):
        rows = self._all("SELECT draft_id FROM change_proposals WHERE user_id=? AND status='pending' "
                         "AND draft_id IS NOT NULL", (user_id,))
        return {r["draft_id"] for r in rows}

    def pending_drafts(self, user_id):
        """{(kind, id)} of every draft a user may view: kind is 'chart' or 'filter' (a draft dashboard)."""
        rows = self._all("SELECT draft_id, tool_args FROM change_proposals WHERE user_id=? AND status='pending' "
                         "AND draft_id IS NOT NULL", (user_id,))
        kinds = {"sql": "chart"}                                   # a SQL change previews as a draft chart
        return {(kinds.get(k, k), r["draft_id"]) for r in rows for k in [json.loads(r["tool_args"]).get("kind", "chart")]}

    def history(self, user_id, dashboard_id, limit=20):
        rows = self._all("SELECT * FROM change_proposals WHERE user_id=? AND metabase_dashboard_id=? "
                         "ORDER BY created_at DESC LIMIT ?", (user_id, dashboard_id, limit))
        return [_to_proposal(r) for r in rows]

    # ---- chat ----
    def add_message(self, user_id, dashboard_id, role, content):
        self._run("INSERT INTO chat_messages(user_id, metabase_dashboard_id, role, content, created_at) VALUES (?,?,?,?,?)",
                  (user_id, dashboard_id, role, content, time.time()))

    def messages(self, user_id, dashboard_id, limit=50):
        rows = self._all("SELECT role, content, created_at FROM chat_messages WHERE user_id=? AND metabase_dashboard_id=? "
                         "ORDER BY id DESC LIMIT ?", (user_id, dashboard_id, limit))
        return [dict(r) for r in reversed(rows)]
