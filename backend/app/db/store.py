"""The app's own database: users, who owns which dashboard, proposals, chat, and the history tables
(audit events, agent traces, backups, rate limits). Tables are defined in db.py.

Store("postgresql+psycopg://...")  real use: the tables come from migrations (alembic upgrade head)
Store("some/file.db")              tests and quick local runs: SQLite, tables created on the spot
Times go in and out as Unix seconds (time.time()), like the rest of the app.
"""

import time
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Select, create_engine, delete, event, func, insert, inspect, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import Executable

from app.core import pricing
from app.core.types import JsonDict, Proposal
from app.db import tables as db
from app.db.tables import (
    agent_traces,
    audit_events,
    backups,
    change_proposals,
    chat_messages,
    dashboard_ideas,
    preferences,
    rate_events,
    users,
)

PROPOSAL_FIELDS = (
    "collection_id",  # where a new or copied dashboard goes (the user's own collection when they may only view)
    "next_steps",  # suggestions Gemini gave with this change; shown once it is approved
    "idea_key",  # the suggestion ("Try it") this change came from: once approved it is no longer suggested
    "old",
    "new",
    "chart_name",
    "param_id",
    "new_default",
    "warnings",
    "layout_action",
    "arrange",  # per_row, height and tabs of a whole-dashboard layout
    "old_sig",
    "new_title",
    "new_display",
    "new_card_id",
    "new_dashboard_id",
    "explain",
    "new_sql",
    "draft_deep",
    "draft_cards",
    "old_query",
    "new_query",
    "edit",
    "database_id",
    "table_id",
    "new_charts",
    "new_filters",
    "new_tabs",
    "heading",
    "items",
    "focus",  # the changed charts, previewed on their own (None: the whole dashboard)
    "tab_name",
    "position",
    "layout_args",
    "tool",  # the tool call that made it, so a later unrelated change can preview it again with its own (BUG-13)
    "args",
    "fingerprint",
    "ops",  # a chart's look: each setting it sets or removes (app/changes/format.py)
    "look",  # a new chart's size and colour: the dashboard's rules, its own pattern, the user's habits
    "counted",  # what a count of rows counts ("orders"): previews say "Number of orders" (BUG-104)
    "tiles",  # the same look on visualizer tiles of that chart (their own settings win over the chart's)
)


def _dt(seconds: float | None = None) -> datetime:
    return datetime.fromtimestamp(time.time() if seconds is None else seconds, tz=timezone.utc)


def _bare(taught_by: str) -> str:
    return taught_by.removeprefix("said:")


def _said(taught_by: str) -> bool:
    return taught_by == "chat" or taught_by.startswith("said:")


def _secs(value: datetime | None) -> float | None:
    if value is None:
        return None
    if value.tzinfo is None:  # SQLite gives back times without a zone; they are UTC
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def _to_proposal(row: Any) -> Proposal:
    d = row.details or {}
    p = {
        "id": row.id,
        "user_id": row.user_id,
        "dashboard_id": row.metabase_dashboard_id,
        "chart_id": row.chart_id,
        "request_text": row.request_text,
        "kind": row.kind,
        "field": row.field,
        "before_state": row.before_state,
        "draft_id": row.draft_id,
        "status": row.status,
        "created_at": _secs(row.created_at),
        "decided_at": _secs(row.decided_at),
    }
    p.update({k: d.get(k) for k in PROPOSAL_FIELDS})
    p["warnings"] = p["warnings"] or []
    return p


def make_engine(target: str) -> Engine:
    url = target if "://" in target else f"sqlite:///{target}"
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _fk_on(conn: Any, _: Any) -> None:
            conn.execute("PRAGMA foreign_keys = ON")

        return engine
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)


class Store:
    def __init__(self, target: str = "app_local.db") -> None:
        self.engine = make_engine(target)
        if self.engine.dialect.name == "sqlite":
            db.metadata.create_all(self.engine)
        elif not inspect(self.engine).has_table("users"):
            raise SystemExit("The app database has no tables yet. Run:  alembic upgrade head")

    def _one(self, stmt: Executable) -> Any:
        with self.engine.connect() as c:
            return c.execute(stmt).first()

    def _all(self, stmt: Executable) -> Sequence[Any]:
        with self.engine.connect() as c:
            return c.execute(stmt).all()

    def _write(self, stmt: Executable) -> Any:
        with self.engine.begin() as c:
            return c.execute(stmt)

    # ---- users (Metabase users who signed in here) ----
    def sign_in_user(self, metabase_user_id: int, email: str) -> JsonDict:
        """The app's row for this Metabase user: made at their first sign-in, email kept up to date."""
        email = email.strip().lower()[:255]
        with self.engine.begin() as c:
            row = c.execute(select(users).where(users.c.metabase_user_id == metabase_user_id)).first()
            other = c.execute(
                select(users.c.id).where(users.c.username == email, users.c.metabase_user_id.is_distinct_from(
                    metabase_user_id))
            ).first()  # fmt: skip
            if other is not None:  # an older account with this email (re-created in Metabase): kept, but set aside
                c.execute(
                    update(users).where(users.c.id == other.id).values(username=f"{email}#old{other.id}", disabled=True)
                )
            if row is None:
                c.execute(insert(users).values(username=email, metabase_user_id=metabase_user_id, created_at=_dt()))
            elif row.username != email:
                c.execute(update(users).where(users.c.id == row.id).values(username=email))
            found = c.execute(select(users).where(users.c.metabase_user_id == metabase_user_id)).first()
        user = self._user(found)
        assert user is not None
        return user

    def set_disabled(self, user_id: int, disabled: bool = True) -> None:
        self._write(update(users).where(users.c.id == user_id).values(disabled=disabled))

    def _user(self, row: Any) -> JsonDict | None:
        return dict(row._mapping, created_at=_secs(row.created_at)) if row else None

    def get_user(self, user_id: int) -> JsonDict | None:
        return self._user(self._one(select(users).where(users.c.id == user_id)))

    # ---- proposals ----
    def save_proposal(self, p: Proposal) -> None:
        self._write(
            insert(change_proposals).values(
                id=p["id"],
                user_id=p["user_id"],
                metabase_dashboard_id=p["dashboard_id"],
                chart_id=p["chart_id"],
                kind=p.get("kind") or "chart",
                field=p["field"],
                request_text=p.get("request_text"),
                details={k: p.get(k) for k in PROPOSAL_FIELDS},
                before_state=p.get("before_state"),
                draft_id=p.get("draft_id"),
                status=p["status"],
                created_at=_dt(p.get("created_at")),
                decided_at=_dt(p["decided_at"]) if p.get("decided_at") else None,
            )
        )

    def update_proposal(self, p: Proposal) -> None:
        self._write(
            update(change_proposals)
            .where(change_proposals.c.id == p["id"])
            .values(
                before_state=p.get("before_state"),
                draft_id=p.get("draft_id"),
                status=p["status"],
                decided_at=_dt(p["decided_at"]) if p.get("decided_at") else None,
                details={k: p.get(k) for k in PROPOSAL_FIELDS},
            )
        )

    def claim(self, proposal_id: str, from_status: str, to_status: str) -> bool:
        """Move a proposal from one status to another only if it is still in the first one: True if this caller won.
        Approve, Undo, Reject and the cleanup claim a proposal first, so two of them never act on it at once."""
        res = self._write(
            update(change_proposals)
            .where(change_proposals.c.id == proposal_id, change_proposals.c.status == from_status)
            .values(status=to_status, decided_at=_dt())
        )
        return bool(res.rowcount == 1)

    def release_stuck(self, cutoff: float, back: dict[str, str]) -> int:
        """Claims older than cutoff (the request died half-way) go back to where they came from."""
        n = 0
        for working, before in back.items():
            n += self._write(
                update(change_proposals)
                .where(change_proposals.c.status == working, change_proposals.c.decided_at < _dt(cutoff))
                .values(status=before)
            ).rowcount
        return n

    def move_trace(self, old_proposal_id: str, new_proposal_id: str) -> None:
        """A narrowed-down bundle replaces its proposal: the chat that asked for it now points at the new one."""
        self._write(
            update(agent_traces)
            .where(agent_traces.c.proposal_id == old_proposal_id)
            .values(proposal_id=new_proposal_id)
        )

    def get_proposal(self, proposal_id: str) -> Proposal | None:
        row = self._one(select(change_proposals).where(change_proposals.c.id == proposal_id))
        return _to_proposal(row) if row is not None else None

    def _pending(self, *where: Any) -> Select[Any]:
        return select(change_proposals).where(change_proposals.c.status == "pending", *where)

    def pending_for(self, user_id: int, dashboard_id: int) -> list[Proposal]:
        return [
            _to_proposal(r)
            for r in self._all(
                self._pending(
                    change_proposals.c.user_id == user_id, change_proposals.c.metabase_dashboard_id == dashboard_id
                )
            )
        ]

    def pending_older_than(self, cutoff: float) -> list[Proposal]:
        return [_to_proposal(r) for r in self._all(self._pending(change_proposals.c.created_at < _dt(cutoff)))]

    def pending_draft_ids(self, user_id: int) -> set[int]:
        return {
            r.draft_id
            for r in self._all(
                self._pending(change_proposals.c.user_id == user_id, change_proposals.c.draft_id.is_not(None))
            )
        }

    def pending_focus(self, user_id: int) -> set[int]:
        """The chart ids a user's pending previews show on their own (the changed charts and their copies)."""
        rows = self._all(self._pending(change_proposals.c.user_id == user_id, change_proposals.c.draft_id.is_not(None)))
        out: set[int] = set()
        for r in rows:
            for c in (r.details or {}).get("focus") or []:
                out |= {int(i) for i in (c.get("before"), c.get("after")) if isinstance(i, int)}
        return out

    def pending_drafts(self, user_id: int) -> set[tuple[str, int]]:
        """{(kind, id)} of every draft a user may view: kind is 'chart' (a draft chart) or a dashboard-draft kind."""
        kinds = {"sql": "chart", "query": "chart"}  # data changes preview as a draft chart
        return {
            (kinds.get(r.kind, r.kind), r.draft_id)
            for r in self._all(
                self._pending(change_proposals.c.user_id == user_id, change_proposals.c.draft_id.is_not(None))
            )
        }

    def history(self, user_id: int, dashboard_id: int, limit: int | None = 20) -> list[Proposal]:
        """The newest changes, and every change that can still be undone however old it is (BUG-52: after 20 newer
        changes an applied one dropped off the list and could no longer be undone). limit=None: all of them."""
        mine = (change_proposals.c.user_id == user_id, change_proposals.c.metabase_dashboard_id == dashboard_id)
        newest = select(change_proposals).where(*mine).order_by(change_proposals.c.created_at.desc())
        rows = self._all(newest if limit is None else newest.limit(limit))
        if limit is not None:
            seen = {r.id for r in rows}
            rows = list(rows) + [
                r for r in self._all(newest.where(change_proposals.c.status == "applied")) if r.id not in seen
            ]
        out = [_to_proposal(r) for r in rows]
        made = select(change_proposals).where(  # BUG-22: the change that made this dashboard is undone from it too
            change_proposals.c.user_id == user_id, change_proposals.c.metabase_dashboard_id != dashboard_id,
            change_proposals.c.kind.in_(("new_dashboard", "duplicate_dashboard")),
            change_proposals.c.status.in_(("applied", "undone")),
        )  # fmt: skip
        out += [p for p in map(_to_proposal, self._all(made)) if p.get("new_dashboard_id") == dashboard_id]
        return out

    def history_count(self, user_id: int, dashboard_id: int) -> int:
        return len(self._all(select(change_proposals.c.id).where(
            change_proposals.c.user_id == user_id, change_proposals.c.metabase_dashboard_id == dashboard_id)))  # fmt: skip

    # ---- chat ----
    def add_message(self, user_id: int, dashboard_id: int, role: str, content: str) -> None:
        self._write(
            insert(chat_messages).values(
                user_id=user_id, metabase_dashboard_id=dashboard_id, role=role, content=content, created_at=_dt()
            )
        )

    def chat_start(self, user_id: int, dashboard_id: int) -> tuple[int, str | None]:
        """(how many messages the chat has, the user's first message)."""
        mine = (chat_messages.c.user_id == user_id, chat_messages.c.metabase_dashboard_id == dashboard_id)
        total = self._all(select(func.count()).select_from(chat_messages).where(*mine))[0][0]
        first = self._all(select(chat_messages.c.content).where(*mine, chat_messages.c.role == "user")
                          .order_by(chat_messages.c.id).limit(1))  # fmt: skip
        return int(total or 0), (first[0].content if first else None)

    def messages(self, user_id: int, dashboard_id: int, limit: int = 50) -> list[JsonDict]:
        rows = self._all(
            select(chat_messages.c.role, chat_messages.c.content, chat_messages.c.created_at)
            .where(chat_messages.c.user_id == user_id, chat_messages.c.metabase_dashboard_id == dashboard_id)
            .order_by(chat_messages.c.id.desc())
            .limit(limit)
        )
        return [{"role": r.role, "content": r.content, "created_at": _secs(r.created_at)} for r in reversed(rows)]

    # ---- history: audit events, agent traces, backups ----
    def audit(
        self,
        action: str,
        user_id: int | None = None,
        dashboard_id: int | None = None,
        proposal_id: str | None = None,
        details: JsonDict | None = None,
    ) -> None:
        self._write(
            insert(audit_events).values(
                action=action,
                user_id=user_id,
                metabase_dashboard_id=dashboard_id,
                proposal_id=proposal_id,
                details=details,
                created_at=_dt(),
            )
        )

    def audit_events(self, user_id: int | None = None, limit: int = 100) -> list[JsonDict]:
        stmt = select(audit_events).order_by(audit_events.c.id.desc()).limit(limit)
        if user_id is not None:
            stmt = stmt.where(audit_events.c.user_id == user_id)
        return [dict(r._mapping, created_at=_secs(r.created_at)) for r in self._all(stmt)]

    def save_trace(
        self,
        user_id: int,
        dashboard_id: int,
        message: str,
        reply: str,
        steps: list[JsonDict] | None,
        outcome: str,
        model: str | None = None,
        proposal_id: str | None = None,
        error: str | None = None,
        latency_ms: int | None = None,
        usage: JsonDict | None = None,
        kind: str = "chat",
        trace_ref: str | None = None,
    ) -> int:
        u = usage or {}
        cost = u.get("cost_usd")  # added up per call by the agent (right when a fallback model answered)
        if cost is None:
            cost = pricing.cost_usd(model, u.get("input_tokens"), u.get("output_tokens"), u.get("cached_tokens"))
        return self._write(
            insert(agent_traces).values(
                user_id=user_id,
                metabase_dashboard_id=dashboard_id,
                message=message,
                reply=reply,
                steps=steps or [],
                outcome=outcome,
                model=model,
                proposal_id=proposal_id,
                error=error,
                latency_ms=latency_ms,
                context_version=u.get("context_version"),
                model_calls=u.get("model_calls"),
                input_tokens=u.get("input_tokens"),
                output_tokens=u.get("output_tokens"),
                cached_tokens=u.get("cached_tokens"),
                kind=kind,
                prompt_version=u.get("prompt_version"),
                route=u.get("route"),
                cost_usd=cost,
                trace_ref=trace_ref,
                created_at=_dt(),
            )
        ).inserted_primary_key[0]

    def trace_ref(self, trace_id: int | None = None, proposal_id: str | None = None) -> str | None:
        """The Phoenix trace id of one chat reply, found by its trace id or by the proposal it made."""
        col = agent_traces.c.id if trace_id is not None else agent_traces.c.proposal_id
        row = self._one(
            select(agent_traces.c.trace_ref).where(col == (trace_id if trace_id is not None else proposal_id))
        )
        return row[0] if row else None

    def set_feedback(self, trace_id: int, user_id: int, value: int | None, note: str | None) -> bool:
        """The user's thumbs on one of their own replies. False when the reply is not theirs."""
        with self.engine.begin() as c:
            done = c.execute(
                update(agent_traces)
                .where(agent_traces.c.id == trace_id, agent_traces.c.user_id == user_id)
                .values(feedback=value, feedback_note=note)
            )
        return bool(done.rowcount)

    def spent(self, seconds: float, user_id: int | None = None) -> float:
        """Dollars spent on Gemini in the last `seconds` (one user, or everyone)."""
        stmt = select(func.coalesce(func.sum(agent_traces.c.cost_usd), 0.0)).where(
            agent_traces.c.created_at >= _dt(time.time() - seconds)
        )
        if user_id is not None:
            stmt = stmt.where(agent_traces.c.user_id == user_id)
        return float(self._one(stmt)[0])

    def traces_since(self, seconds: float) -> list[JsonDict]:
        """Every trace in the window, for the usage metrics: the texts shortened, and with its proposal's kind and
        status (approved, undone...) and whether its owner approved it in the audit log."""
        cols = [c for c in agent_traces.c if c.name not in ("message", "reply")]
        approved = (  # an approval comes after its chat, so only the window's approvals are needed
            select(audit_events.c.proposal_id, audit_events.c.user_id)
            .where(audit_events.c.action == "approved", audit_events.c.created_at >= _dt(time.time() - seconds))
            .distinct()
            .subquery()
        )
        rows = self._all(
            select(
                *cols,
                func.substr(agent_traces.c.message, 1, 300).label("message"),
                func.substr(agent_traces.c.reply, 1, 2000).label("reply"),
                users.c.username,
                change_proposals.c.kind.label("change_kind"),
                change_proposals.c.status.label("change_status"),
                approved.c.user_id.label("approved_by"),
            )
            .join(users, users.c.id == agent_traces.c.user_id)
            .outerjoin(change_proposals, change_proposals.c.id == agent_traces.c.proposal_id)
            .outerjoin(
                approved,
                (approved.c.proposal_id == agent_traces.c.proposal_id) & (approved.c.user_id == agent_traces.c.user_id),
            )
            .where(agent_traces.c.created_at >= _dt(time.time() - seconds))
            .order_by(agent_traces.c.id)
        )
        return [dict(r._mapping, created_at=_secs(r.created_at)) for r in rows]

    def traces(self, limit: int = 50, user_id: int | None = None) -> list[JsonDict]:
        stmt = select(agent_traces).order_by(agent_traces.c.id.desc()).limit(limit)
        if user_id is not None:
            stmt = stmt.where(agent_traces.c.user_id == user_id)
        return [dict(r._mapping, created_at=_secs(r.created_at)) for r in self._all(stmt)]

    def save_backup(self, proposal_id: str, name: str, state: JsonDict) -> int:
        return self._write(
            insert(backups).values(proposal_id=proposal_id, name=name, state=state, created_at=_dt())
        ).inserted_primary_key[0]

    def backups_for(self, proposal_id: str) -> list[JsonDict]:
        rows = self._all(select(backups).where(backups.c.proposal_id == proposal_id).order_by(backups.c.id))
        return [dict(r._mapping, created_at=_secs(r.created_at)) for r in rows]

    # ---- rate limits (login lockout, chat limit) ----
    # ---- suggestions ----
    def saved_ideas(self, dashboard_id: int) -> JsonDict | None:
        row = self._one(select(dashboard_ideas).where(dashboard_ideas.c.metabase_dashboard_id == dashboard_id))
        return dict(row._mapping, created_at=_secs(row.created_at)) if row else None

    def save_ideas(self, dashboard_id: int, fingerprint: str, ideas: list[JsonDict]) -> None:
        key = dashboard_ideas.c.metabase_dashboard_id == dashboard_id
        values = {"fingerprint": fingerprint, "ideas": ideas, "created_at": _dt()}
        try:
            with self.engine.begin() as c:
                if not c.execute(update(dashboard_ideas).where(key).values(**values)).rowcount:
                    c.execute(insert(dashboard_ideas).values(metabase_dashboard_id=dashboard_id, **values))
        except IntegrityError:  # two requests made ideas for the same dashboard at once: the other one saved them
            pass

    # ---- memory: a dashboard's rules and a user's habits (app/services/memory.py decides what they mean) ----
    def preferences(self, scope: str, target: int) -> list[JsonDict]:
        rows = self._all(select(preferences).where(preferences.c.scope == scope, preferences.c.target == target)
                         .order_by(preferences.c.id))  # fmt: skip
        return [dict(r._mapping, updated_at=_secs(r.updated_at), changes=list(r.changes or [])) for r in rows]

    def preference(self, pref_id: int) -> JsonDict | None:
        row = self._one(select(preferences).where(preferences.c.id == pref_id))
        return dict(row._mapping, changes=list(row.changes or [])) if row else None

    def remember(self, scope: str, target: int, dashboard_id: int | None, user_id: int, key: str, value: Any,
                 source: str, taught_by: str) -> JsonDict:  # fmt: skip
        """Upsert one rule. The same value again: seen once more (taught_by added); a new value replaces the old
        one and starts again. `taught_by`: the approved change's id ("said:<id>" when its request said "always"), or
        "chat" for a rule the user said in chat. A rule is "said" while something that said it still teaches it."""
        where = (preferences.c.scope == scope, preferences.c.target == target, preferences.c.key == key)
        for _ in range(2):  # a second request saving the same rule at once: read it again and add to it
            with self.engine.begin() as c:
                row = c.execute(select(preferences).where(*where)).first()
                if row is not None and row.value == value:
                    taught = [t for t in (row.changes or []) if _bare(t) != _bare(taught_by)] + [taught_by]
                    src = "said" if any(_said(t) for t in taught) else "repeated"
                else:
                    taught, src = [taught_by], "said" if _said(taught_by) else source
                values = {"value": value, "source": src, "seen": len(taught), "changes": taught,
                          "from_change": None if taught_by == "chat" else _bare(taught_by), "user_id": user_id,
                          "metabase_dashboard_id": dashboard_id, "updated_at": _dt()}  # fmt: skip
                try:
                    if row is None:
                        c.execute(insert(preferences).values(scope=scope, target=target, key=key, **values))
                    else:
                        c.execute(update(preferences).where(preferences.c.id == row.id).values(**values))
                    break
                except IntegrityError:
                    continue
        return next(r for r in self.preferences(scope, target) if r["key"] == key)

    def forget_change(self, proposal_id: str, places: list[tuple[str, int]]) -> int:
        """Undo: what this change taught is taken away. A rule no change or chat still teaches is removed."""
        gone = 0
        for scope, target in places:
            for r in self.preferences(scope, target):
                if proposal_id not in [_bare(t) for t in r["changes"]]:
                    continue
                left = [t for t in r["changes"] if _bare(t) != proposal_id]
                if not left:
                    self._write(delete(preferences).where(preferences.c.id == r["id"]))
                    gone += 1
                else:
                    self._write(update(preferences).where(preferences.c.id == r["id"]).values(
                        changes=left, seen=len(left), from_change=next((_bare(t) for t in reversed(left) if t != "chat"),
                                                                       None),
                        source="said" if any(_said(t) for t in left) else "repeated"))  # fmt: skip
        return gone

    def forget_preference(self, pref_id: int) -> None:
        self._write(delete(preferences).where(preferences.c.id == pref_id))

    def dismissed_ideas(self, user_id: int, dashboard_id: int, within_seconds: float) -> set[str]:
        rows = self._all(
            select(audit_events.c.details).where(
                audit_events.c.action == "idea_dismissed",
                audit_events.c.user_id == user_id,
                audit_events.c.metabase_dashboard_id == dashboard_id,
                audit_events.c.created_at >= _dt(time.time() - within_seconds),
            )
        )
        return {str((r.details or {}).get("key")) for r in rows}

    def ideas_done(self, dashboard_id: int) -> set[str]:
        """Suggestions whose change was approved on this dashboard (for everyone) and not undone since."""
        rows = self._all(
            select(audit_events.c.action, audit_events.c.details)
            .where(
                audit_events.c.action.in_(("idea_applied", "idea_undone")),
                audit_events.c.metabase_dashboard_id == dashboard_id,
            )
            .order_by(audit_events.c.id)
        )
        done: set[str] = set()
        for r in rows:
            key = str((r.details or {}).get("key"))
            (done.add if r.action == "idea_applied" else done.discard)(key)
        return done

    def rate_add(self, kind: str, key: str | int) -> None:
        self._write(insert(rate_events).values(kind=kind, key=str(key), created_at=_dt()))

    def rate_count(self, kind: str, key: str | int, window_seconds: float) -> int:
        return self._one(
            select(func.count())
            .select_from(rate_events)
            .where(
                rate_events.c.kind == kind,
                rate_events.c.key == str(key),
                rate_events.c.created_at >= _dt(time.time() - window_seconds),
            )
        )[0]

    def rate_clear(self, kind: str, key: str | int) -> None:
        self._write(delete(rate_events).where(rate_events.c.kind == kind, rate_events.c.key == str(key)))

    def rate_prune(self, older_than_seconds: float = 86400) -> int:
        """Old counter rows are useless; delete them (called by the cleanup loop)."""
        return self._write(
            delete(rate_events).where(rate_events.c.created_at < _dt(time.time() - older_than_seconds))
        ).rowcount
