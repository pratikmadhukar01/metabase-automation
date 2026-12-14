"""The app's own database tables (SQLAlchemy Core). One place that says what the database looks like.

Postgres in real use (DATABASE_URL in .env), SQLite for tests and quick local runs.
Changing a table: edit it here, then make a migration:
    alembic revision --autogenerate -m "what changed"
    alembic upgrade head
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Table,
    Text,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()
Json = JSON().with_variant(JSONB(), "postgresql")
Id = BigInteger().with_variant(Integer(), "sqlite")  # SQLite only auto-numbers INTEGER primary keys


def _now() -> Column[datetime]:
    return Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now())


users = Table(
    "users",
    metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("username", String(100), nullable=False, unique=True),
    Column("password_hash", Text, nullable=False),
    Column("disabled", Boolean, nullable=False, server_default=false()),
    _now(),
)

user_dashboards = Table(
    "user_dashboards",
    metadata,
    Column("user_id", Id, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("metabase_dashboard_id", Integer, primary_key=True),
    Column("name", Text, nullable=False),
    _now(),
)

# one row per proposed change: what was asked, what it would do, what happened to it
change_proposals = Table(
    "change_proposals",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("user_id", Id, ForeignKey("users.id"), nullable=False),
    Column("metabase_dashboard_id", Integer, nullable=False),
    Column("chart_id", Integer, nullable=False),
    Column(
        "kind", String(40), nullable=False
    ),  # chart, sql, query, filter, layout, duplicate_chart, duplicate_dashboard, dashboard_edit,
    # new_chart, new_dashboard, bundle (several changes from one message)
    Column("field", String(40), nullable=False),
    Column("request_text", Text),
    Column("details", Json, nullable=False),  # old / new values and everything needed to apply it
    Column("before_state", Json),  # what Undo puts back
    Column("draft_id", Integer),
    Column("status", String(20), nullable=False),  # pending, applied, rejected, undone, superseded, expired, stale
    _now(),
    Column("decided_at", DateTime(timezone=True)),
    Index("ix_proposals_user_dash_status", "user_id", "metabase_dashboard_id", "status"),
    Index("ix_proposals_status_created", "status", "created_at"),
)

chat_messages = Table(
    "chat_messages",
    metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("user_id", Id, ForeignKey("users.id"), nullable=False),
    Column("metabase_dashboard_id", Integer, nullable=False),
    Column("role", String(20), nullable=False),  # user or assistant
    Column("content", Text, nullable=False),
    _now(),
    Index("ix_chat_user_dash", "user_id", "metabase_dashboard_id", "id"),
)

# one row per chat turn: what Gemini did, how long it took, what came out. For debugging and evals on real traffic.
agent_traces = Table(
    "agent_traces",
    metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("user_id", Id, ForeignKey("users.id"), nullable=False),
    Column("metabase_dashboard_id", Integer, nullable=False),
    Column("model", String(100)),
    Column("message", Text, nullable=False),
    Column("reply", Text),
    Column("steps", Json, nullable=False),  # [{"tool", "args", "error"}]
    Column("outcome", String(20), nullable=False),  # proposal, answer, error
    Column("proposal_id", String(32)),
    Column("error", Text),
    Column("latency_ms", Integer),
    Column("context_version", String(20)),  # which contexts.py design answered (v1, v2, ...)
    Column("model_calls", Integer),  # round trips to Gemini for this turn
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("cached_tokens", Integer),  # input tokens Gemini served from its cache
    Column("kind", String(10)),  # chat (a chat message) or ideas (dashboard ideas); empty = chat
    Column("prompt_version", String(40)),  # e.g. v3@1a2b3c4d: the version plus a hash of its fixed rules and tools
    Column("route", String(20)),  # which model the request was sent to and why: default, strong, fallback
    Column("cost_usd", Float),  # what this request cost (app/core/pricing.py); empty = price unknown
    Column("feedback", SmallInteger),  # the user's thumbs: 1 up, -1 down
    Column("feedback_note", Text),
    Column("trace_ref", String(32)),  # this chat's trace id in Phoenix (app/core/tracing.py); empty when tracing is off
    _now(),
    Index("ix_traces_created", "created_at"),
    Index("ix_traces_proposal", "proposal_id"),
)

# append-only: who did what, when. Never updated or deleted by the app.
audit_events = Table(
    "audit_events",
    metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("user_id", Id),  # null for a failed login with an unknown name
    Column("action", String(40), nullable=False),  # login_ok, login_failed, proposed, approved, rejected, undone, ...
    Column("metabase_dashboard_id", Integer),
    Column("proposal_id", String(32)),
    Column("details", Json),
    _now(),
    Index("ix_audit_user_created", "user_id", "created_at"),
)

# a copy of what a change replaced, saved before the change is applied
backups = Table(
    "backups",
    metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("proposal_id", String(32), nullable=False),
    Column("name", String(200), nullable=False),  # e.g. chart_41, layout_4
    Column("state", Json, nullable=False),
    _now(),
    Index("ix_backups_proposal", "proposal_id"),
)

# login failures and chat messages, counted per time window (lockout and rate limit survive restarts)
rate_events = Table(
    "rate_events",
    metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("kind", String(20), nullable=False),  # login_fail, chat
    Column("key", String(200), nullable=False),  # username or user id
    _now(),
    Index("ix_rate_kind_key_created", "kind", "key", "created_at"),
)

# business ideas Gemini suggested for a dashboard: kept until the dashboard changes, so opening it costs no AI call
dashboard_ideas = Table(
    "dashboard_ideas",
    metadata,
    Column("metabase_dashboard_id", Id, primary_key=True),
    Column("fingerprint", String(64), nullable=False),  # what the dashboard looked like when the ideas were made
    Column("ideas", Json, nullable=False),
    _now(),
)
