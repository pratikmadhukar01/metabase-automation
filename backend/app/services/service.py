"""All the product rules in plain Python (no web framework), so they can be tested on their own.

The web layer (app/main.py) only turns requests into calls to this class.
"""

import inspect
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Iterable
from typing import Any, Protocol, TypeVar

from app import changes
from app.ai import ideas as idea_rules
from app.ai import llm, tools
from app.changes import bundle as bundles
from app.changes import dashboard as dashboard_changes
from app.changes import format as format_changes
from app.changes import query as query_changes
from app.changes import removals
from app.changes.drafts import open_on_change, set_focus
from app.core import pricing, tracing
from app.core.types import JsonDict, Proposal
from app.db.store import Store
from app.integrations import mbql
from app.integrations import metabase as m
from app.integrations import shapes
from app.services import memory, metrics
from app.services.access import Access, MetabaseAccess, NotSignedIn

log = logging.getLogger(__name__)
T = TypeVar("T")

NEW_DASHBOARD_KINDS = ("duplicate_dashboard", "new_dashboard")  # on Approve these become the user's dashboards
CHAT_LIMIT = 30  # chat messages per user per 10 minutes
# while a request works on a proposal it holds one of these statuses, so no other request can act on it at once
APPROVING, UNDOING, CLOSING = "approving", "undoing", "closing"
STUCK_SECONDS = 600  # a claim older than this belongs to a request that died: the cleanup puts it back
DAY = 86400


def budget(name: str, default: float) -> float:
    """A dollar limit from .env (USER_DAILY_BUDGET_USD, APP_DAILY_BUDGET_USD). 0 = no limit."""
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


LOGIN_LIMIT = 5  # failed logins per username per minute, then locked for that minute
FIELD_LABEL = {
    "display": "chart type",
    "name": "title",
    "description": "description",
    "visualization_settings": "look",
    "filter": "dashboard filter",
    "layout": "layout",
    "duplicate": "copy",
    "sql": "SQL query",
    "query": "chart data",
    "dashboard": "dashboard",
    "new_chart": "new chart",
    "new_dashboard": "new dashboard",
    "bundle": "several changes",
}


class ChatAgent(Protocol):
    """What chat() needs from the AI side (app.ai.agent in the app, a fake in tests)."""

    def handle(self, service: "Service", user_id: int, dashboard_id: int, message: str) -> JsonDict: ...


class ConfirmFirst(Exception):
    """The changes need the user's "yes" in the chat before a preview is built. str(e) is the question."""


class ServiceError(Exception):
    """An error with an HTTP-style status the web layer can pass on."""

    def __init__(self, status: int, message: str) -> None:  # noqa: B042  (str(error) is the plain message on purpose)
        super().__init__(message)
        self.status = status
        self.message = message


def _writes_sql(p: Proposal) -> bool:
    """Whether a proposal (or any part of a bundle) writes SQL."""
    return any(i.get("kind") == "sql" or i.get("new_sql") for i in (p.get("items") or [p]))


def _chart_label(p: Proposal) -> str:
    return str(p.get("chart_name") or "Chart " + str(p["chart_id"]))


def public(p: Proposal) -> JsonDict:
    """What the front end is allowed to see about a proposal, in business words (no code names, no SQL). A bundle also
    lists its changes ("items")."""
    from app.ai import plain

    return plain.proposal_texts(_public(p))


def _public(p: Proposal) -> JsonDict:
    if p.get("kind") == "bundle":
        items = [
            _public(dict(i, id="", dashboard_id=p["dashboard_id"], status=p["status"])) for i in p.get("items") or []
        ]
        out = _public_one(p)
        out["items"] = [
            {k: i[k] for k in ("kind", "chart_id", "chart_name", "field_label", "old", "new", "explain", "summary")}
            | {"counted": i.get("counted")}
            for i in items
        ]
        out["summary"] = f"{len(items)} changes: " + "; ".join(i["summary"].rstrip(". ") for i in items)
        return out
    return _public_one(p)


def _public_one(p: Proposal) -> JsonDict:
    label = FIELD_LABEL.get(p["field"], p["field"])
    return {
        "id": p["id"],
        "kind": p.get("kind") or "chart",
        "dashboard_id": p["dashboard_id"],
        "chart_id": p["chart_id"],
        "draft_id": p.get("draft_id"),
        "chart_name": p.get("chart_name"),
        "field": p["field"],
        "field_label": label,
        "old": p["old"],
        "new": p["new"],
        "status": p["status"],
        "created_at": p.get("created_at"),
        "warnings": p.get("warnings") or [],
        "removes": len(removals.removed_charts(p.get("items") or [p])),  # charts taken off: the preview warns in red
        "new_dashboard_id": p.get("new_dashboard_id"),
        "explain": p.get("explain"),
        "new_sql": p.get("new_sql"),
        "counted": p.get("counted"),  # what a count counts ("orders"): shown as "Number of orders" (BUG-104)
        "idea_key": p.get("idea_key"),  # the suggestion this change came from
        "focus": p.get("focus") if p.get("status") == "pending" else None,  # the changed charts, previewed alone
        "summary": (
            f'{p.get("chart_name")}: {p.get("explain") or "the SQL query changes"}'
            if p.get("kind") == "sql"
            # a copy leaves its source as it is: "Monthly orders and revenue: A new chart ..." read as that chart
            # changing (v3 live)
            else (
                f'{p["new"]} (based on "{p.get("chart_name")}", which stays as it is)'
                if p.get("kind") == "duplicate_chart" and p.get("chart_name")
                else (
                    f'{p.get("chart_name")}: {p["new"]}'
                    if p.get("kind")
                    in ("duplicate_chart", "duplicate_dashboard", "query", "new_chart", "new_dashboard")
                    else (
                        f'{p.get("chart_name")}: {shown(p["old"])} -> {shown(p["new"])}'
                        if p.get("kind") in ("filter", "layout", "dashboard_edit", "format")
                        else f'{_chart_label(p)}: {label} {shown(p["old"])} -> {shown(p["new"])}'
                    )
                )
            )
        ),
    }


def shown(value: Any) -> str:
    """A value in words: quoted, or (empty) when there is none (BUG-45: a description "None")."""
    return "(empty)" if value is None or str(value).strip() in ("", "None") else f'"{value}"'


def _same_target(a: Proposal, b: Proposal) -> bool:
    """Both change the same thing, so the later one replaces the earlier: the same chart, a new chart and its
    correction, or the same dashboard-wide setting (layout of all charts, tabs and filters)."""
    if a.get("kind") == "new_chart" or b.get("kind") == "new_chart":  # the same new chart, made again
        if a.get("kind") != b.get("kind"):
            return False
        ta, tb = ((x.get("args") or {}).get("table") or x.get("table_id") for x in (a, b))
        words = [{w for w in str(x.get("new_title") or "").lower().split() if len(w) > 3} for x in (a, b)]
        return ta == tb or bool(words[0] & words[1])
    if a.get("chart_id") or b.get("chart_id"):
        return a.get("chart_id") == b.get("chart_id")
    return a.get("kind") == b.get("kind")


def _last_of_each(items: list[Proposal]) -> list[Proposal]:
    """Two changes to the same thing (the same chart field, the same filter's value): keep the later one."""

    def key(i: Proposal) -> tuple[Any, ...] | None:
        if i.get("kind") in (None, "chart", "sql", "query"):
            return (i.get("kind"), i.get("chart_id"), i.get("field"))
        if i.get("kind") == "filter":
            return ("filter", i.get("param_id"))
        if i.get("kind") == "format":  # the same settings of the same chart
            return ("format", i.get("chart_id"), json.dumps(sorted(o["path"] for o in i.get("ops") or [])))
        edit = i.get("edit") or {}
        if i.get("kind") == "dashboard_edit" and edit.get("type") == "add_tab":  # the same new tab, made again
            return ("add_tab", str(edit.get("name")).lower())  # (BUG-09 live: "Cities" proposed twice, then refused)
        if i.get("kind") == "dashboard_edit" and edit.get("type") == "add_filter":
            return ("add_filter", str((edit.get("param") or {}).get("name")).lower())
        return None

    out: list[Proposal] = []
    for i in items:
        k = key(i)
        out = [o for o in out if k is None or key(o) != k] + [i]
    return out


class Service:
    def __init__(self, store: Store, access: Access | None = None) -> None:
        self.store = store  # login failures and chat counts live in the database, so limits survive restarts
        self.access: Access = access or MetabaseAccess()  # who may see and change what: Metabase decides
        self._offers: dict[tuple[int, int], tuple[float, list[JsonDict]]] = {}  # charts last offered in the chat

    # ---------- charts offered in the chat (checked), so a "yes" builds exactly those ----------
    OFFER_TTL = 3600  # an hour: an older "yes" goes through the AI again

    def remember_offer(self, user_id: int, dashboard_id: int, offered: list[JsonDict]) -> None:
        self._offers[(user_id, dashboard_id)] = (time.time(), [o["spec"] for o in offered if o.get("spec")])

    def offered_specs(self, user_id: int, dashboard_id: int) -> list[JsonDict]:
        """The checked charts of the last offer on this dashboard ([] when none, or older than an hour)."""
        at, specs = self._offers.get((user_id, dashboard_id), (0.0, []))
        return specs if time.time() - at < self.OFFER_TTL else []

    # ---------- signing in: with the person's Metabase account ----------
    def login(self, email: str, password: str) -> tuple[JsonDict, str]:
        """Metabase checks the email and password. Returns the app's user row and their Metabase session token
        (the password is never kept)."""
        email = email.strip().lower()
        if self.store.rate_count("login_fail", email, 60) >= LOGIN_LIMIT:
            self.store.audit("login_locked", details={"username": email[:100]})
            log.warning("login locked: too many failures for %r", email[:100])
            raise ServiceError(429, "Too many attempts. Please wait a minute.")
        try:
            token = m.sign_in(email, password)
        except m.SignInFailed as e:
            self.store.rate_add("login_fail", email)
            self.store.audit("login_failed", details={"username": email[:100]})
            log.warning("login failed for %r", email[:100])
            raise ServiceError(401, str(e))
        with m.as_user(token):
            me = m.current_user()
        user = self.store.sign_in_user(me["metabase_user_id"], me["email"] or email)
        if user.get("disabled"):
            m.sign_out(token)
            self.store.audit("login_failed", user_id=user["id"], details={"reason": "disabled in this app"})
            raise ServiceError(403, "Your account is blocked in this app. Ask an admin.")
        self.store.rate_clear("login_fail", email)
        self.store.audit("login_ok", user_id=user["id"])
        log.info("login ok user=%s (metabase user %s)", user["id"], me["metabase_user_id"])
        return dict(user, is_superuser=me["is_superuser"], name=me["name"]), token

    @staticmethod
    def session_for(user: JsonDict, token: str) -> JsonDict:
        """What the sign-in cookie (signed, httponly) holds: the user id and their own Metabase session token."""
        return {"uid": user["id"], "mb": token, "admin": bool(user.get("is_superuser")), "name": user.get("name")}

    def session_user(self, session: JsonDict) -> JsonDict | None:
        """The signed-in user (with their Metabase session), or None: no session, user gone or blocked here.
        Whether the Metabase session still works is Metabase's answer, on the next call."""
        uid, token = session.get("uid"), session.get("mb")
        user = self.store.get_user(uid) if isinstance(uid, int) and isinstance(token, str) and token else None
        if not user or user.get("disabled"):
            return None
        return dict(user, metabase_session=token, is_superuser=bool(session.get("admin")), name=session.get("name"))

    def logout(self, session: JsonDict) -> None:
        if isinstance(session.get("mb"), str):
            m.sign_out(session["mb"])  # the token stops working at once, also in Metabase

    # ---------- access: Metabase decides ----------
    def dashboards(self, user_id: int) -> list[JsonDict]:
        return self._ask(lambda: self.access.dashboards(user_id))

    def visible_dashboards(self, user_id: int) -> list[JsonDict]:
        """The dashboards the user may open (with can_write), as Metabase says now."""
        return self.dashboards(user_id)

    def _ask(self, fn: Callable[[], T]) -> T:
        try:
            return fn()
        except NotSignedIn:
            raise ServiceError(401, "Please sign in.")

    # ---- suggestions: tips (our code) and business ideas (Gemini, saved) shown when a dashboard opens ----
    def _suggestions(self, user_id: int, dashboard_id: int, snap: tuple) -> JsonDict:
        text, fingerprint, dash, tables = snap
        hidden = self.store.dismissed_ideas(user_id, dashboard_id, idea_rules.DISMISS_SECONDS)
        hidden |= self.store.ideas_done(dashboard_id)  # already on the dashboard (tips are worked out afresh anyway)
        names = {str((dc.get("card") or {}).get("name") or "").lower() for dc in dash.get("dashcards") or []}
        saved = self.store.saved_ideas(dashboard_id)
        fresh = idea_rules.is_fresh(saved, fingerprint)
        ideas = [  # made for another state of the dashboard: out of date, so not shown
            i
            for i in (saved or {}).get("ideas") or []
            if fresh and i["key"] not in hidden and i["title"].lower() not in names
        ]
        tips = [t for t in idea_rules.tips(dash, tables) if t["key"] not in hidden]
        chips, seen = [], set()
        for i in ideas + tips:  # what to show above the chat box: ideas first, tips fill the rest
            if i["title"].lower() not in seen:
                seen.add(i["title"].lower())
                chips.append(i)
        return {
            "chips": chips[: idea_rules.MAX_SUGGESTIONS],
            "tips": tips,
            "ideas": ideas,
            "ideas_fresh": fresh,
            "state": fingerprint[:12],  # the dashboard state these are for
        }

    def _link_idea(self, user_id: int, p: Proposal, key: str) -> None:
        full = self._mine(user_id, p["id"], {"pending"})
        full["idea_key"] = p["idea_key"] = key
        self.store.update_proposal(full)

    def set_next_steps(self, user_id: int, proposal_id: str, raw: Any) -> list[JsonDict]:
        """Keep the next steps Gemini gave with a change on that change, until it is approved. Cleaned here."""
        p = self._mine(user_id, proposal_id, {"pending"})
        names = {str(i.get("new_title") or i.get("chart_name") or "").lower() for i in p.get("items") or [p]}
        p["next_steps"] = idea_rules.clean_ideas(raw, names - {""}, source="next")
        self.store.update_proposal(p)
        return p["next_steps"]

    def _save_next_steps(self, p: Proposal) -> None:
        """An approved change brings its next steps: they become the dashboard's ideas (no extra Gemini call)."""
        if not p.get("next_steps"):
            return
        target = int(p.get("new_dashboard_id") or 0) if p.get("kind") in NEW_DASHBOARD_KINDS else int(p["dashboard_id"])
        if not target:
            return
        try:
            _, fingerprint, dash, _ = idea_rules.snapshot(target)
        except m.MetabaseError as e:  # suggestions are optional: never fail an approve over them
            log.warning("next steps not saved for proposal %s: %s", p["id"], e)
            return
        names = {str((dc.get("card") or {}).get("name") or "").lower() for dc in dash.get("dashcards") or []}
        steps = [s for s in p["next_steps"] if s["title"].lower() not in names]
        if steps:
            self.store.save_ideas(target, fingerprint, steps)

    def suggestions(self, user_id: int, dashboard_id: int) -> JsonDict:
        """What to show when the dashboard opens. No AI call: business ideas come from the saved ones."""
        self.require_dashboard(user_id, dashboard_id)
        return self._suggestions(user_id, dashboard_id, idea_rules.snapshot(dashboard_id))

    def make_ideas(self, user_id: int, dashboard_id: int, model: Any) -> JsonDict:
        """Ask the model for business ideas, unless the saved ones still fit (then no call). Capped per user per day."""
        self.require_dashboard(user_id, dashboard_id)
        snap = idea_rules.snapshot(dashboard_id)
        text, fingerprint, dash, _ = snap
        if not idea_rules.is_fresh(self.store.saved_ideas(dashboard_id), fingerprint):
            if model is None:
                raise ServiceError(503, f"Business ideas need an AI model: {llm.problem() or 'LLM_MODEL in .env'}")
            if self.store.rate_count("ideas", user_id, 86400) >= idea_rules.IDEAS_PER_DAY:
                raise ServiceError(429, "That's all the new ideas for today. The tips still work; ask again tomorrow.")
            self.check_budget(user_id)
            self.store.rate_add("ideas", user_id)
            started = time.time()
            model_name = getattr(model, "model", None) or llm.model_setting()
            names = {str((dc.get("card") or {}).get("name") or "").lower() for dc in dash.get("dashcards") or []}
            try:
                with tracing.span("ideas", tracing.LLM, {"metadata": {"dashboard_id": dashboard_id}}) as s:
                    ideas, usage = idea_rules.ask_gemini(
                        model, text, names, idea_rules.tables_text(dash), self._last_change(user_id, dashboard_id)
                    )
                    dropped: list[JsonDict] = []
                    ideas = idea_rules.checked_ideas(ideas, dash, dropped)  # only what can really be built
                    cost = pricing.cost_usd(model_name, usage.get("input"), usage.get("output"), usage.get("cached"))
                    tracing.attrs(s, tracing.llm_values(model_name, usage, cost))
                    tracing.attrs(s, {"output.value": [i["title"] for i in ideas], "user.id": str(user_id)})
            except Exception as e:  # quota, timeout, a bad reply: ideas are optional, the dashboard works on
                log.warning("ideas for dashboard %s failed: %s: %s", dashboard_id, type(e).__name__, e)
                self.store.save_trace(
                    user_id,
                    dashboard_id,
                    "(dashboard ideas)",
                    "",
                    [],
                    "error",
                    model=model_name,
                    error=f"{type(e).__name__}: {str(e)[:500]}",
                    latency_ms=int((time.time() - started) * 1000),
                    usage={"prompt_version": idea_rules.prompt_version()},
                    kind="ideas",
                )
                raise ServiceError(503, "I could not think of ideas just now. Please try again later.")
            self.store.save_trace(
                user_id,
                dashboard_id,
                "(dashboard ideas)",
                "; ".join(i["title"] for i in ideas),
                [{"tool": "dropped_idea", "args": d, "error": d["why"]} for d in dropped],
                "ideas",
                model=model_name,
                latency_ms=int((time.time() - started) * 1000),
                kind="ideas",
                usage={
                    "model_calls": 1,
                    "input_tokens": usage.get("input", 0),
                    "output_tokens": usage.get("output", 0),
                    "cached_tokens": usage.get("cached", 0),
                    "prompt_version": idea_rules.prompt_version(),
                },
            )
            self.store.save_ideas(dashboard_id, fingerprint, ideas)
            self.store.audit("ideas_made", user_id, dashboard_id, details={"count": len(ideas), "usage": usage})
        return self._suggestions(user_id, dashboard_id, snap)

    def _last_change(self, user_id: int, dashboard_id: int) -> str:
        """The change just approved or undone here (in the last hour), so the next steps can follow from it."""
        for p in self.store.history(user_id, dashboard_id, 1):
            when = p.get("decided_at") or p.get("created_at") or 0
            if p.get("status") in ("applied", "undone") and time.time() - float(when) < 3600:
                verb = "undone" if p["status"] == "undone" else "approved"
                return f"{public(p)['summary'][:300]} ({verb})"
        return ""

    def suggestion_feedback(self, user_id: int, dashboard_id: int, key: str, action: str) -> None:
        """Remember which suggestions help: "used" ones are counted, "dismissed" ones stay hidden for a while."""
        self.require_dashboard(user_id, dashboard_id)
        if action not in ("used", "dismissed"):
            raise ServiceError(400, "action must be used or dismissed")
        self.store.audit(f"idea_{action}", user_id, dashboard_id, details={"key": str(key)[:120]})

    def require_dashboard(self, user_id: int, dashboard_id: int, write: bool = False) -> str:
        """The user's access to this dashboard ('write' or 'read'), asked from Metabase. Refused when they may not
        open it, or (write=True) may not change it."""
        level = self._ask(lambda: self.access.level(user_id, dashboard_id))
        if level is None:
            raise ServiceError(403, "You do not have access to that dashboard.")
        if write and level != "write":
            raise ServiceError(
                403,
                "You can view this dashboard but not change it (in Metabase you have view access only). Ask a "
                "Metabase admin for edit access, or ask me to make a copy in your own collection.",
            )
        return level

    def _require_for(self, user_id: int, p: Proposal) -> None:
        """Changing a dashboard needs edit access to it; making a new one (a copy, a new dashboard) only needs to
        see the one it starts from (it goes where the user may add)."""
        kinds = [i.get("kind") for i in p.get("items") or []] if p.get("kind") == "bundle" else [p.get("kind")]
        self.require_dashboard(user_id, p["dashboard_id"], write=any(k not in NEW_DASHBOARD_KINDS for k in kinds))

    def context(self, user_id: int, dashboard_ids: Iterable[int] | None = None) -> tools.Context:
        ids = dashboard_ids if dashboard_ids is not None else [d["id"] for d in self.dashboards(user_id)]
        ctx = tools.Context(user_id, ids)
        ctx.load_rules = lambda dashboard_id: memory.rules(self.store, user_id, dashboard_id)
        return ctx

    def proposal(self, user_id: int, proposal_id: str) -> Proposal:
        """One of the user's proposals as it is now (a reopened preview checks it is still waiting: BUG-29)."""
        p = self.store.get_proposal(proposal_id)
        if not p or p["user_id"] != user_id:
            raise ServiceError(404, "Proposal not found.")
        return p

    def _mine(self, user_id: int, proposal_id: str, allowed_status: set[str]) -> Proposal:
        p = self.store.get_proposal(proposal_id)
        if not p or p["user_id"] != user_id:  # same answer for "missing" and "not yours"
            raise ServiceError(404, "Proposal not found.")
        if p["status"] not in allowed_status:
            raise ServiceError(409, f"This proposal is already {p['status']}.")
        return p

    # ---------- embed tokens (called by the guest embed whenever it needs a new one) ----------
    def embed_token(self, user_id: int, entity_type: str, entity_id: Any) -> str:
        """A signed embed shows the item whatever the viewer's Metabase permissions: so the user's own access is
        checked first, every time (or it is a preview copy of their own change)."""
        if not isinstance(entity_id, int) or isinstance(entity_id, bool):
            raise ServiceError(400, "entityId must be a number.")
        if entity_type == "dashboard":
            if not any(
                k in changes.DASH_KINDS and i == entity_id for k, i in self.store.pending_drafts(user_id)
            ):  # a draft dashboard under review
                self.require_dashboard(user_id, entity_id)
            m.publish_dashboard(entity_id)
            return m.sign_token("dashboard", entity_id)
        if entity_type == "question":
            if (
                ("chart", entity_id) not in self.store.pending_drafts(user_id)
                and entity_id not in self.store.pending_focus(user_id)  # a changed chart of a preview, shown alone
            ) and not self._ask(lambda: self.access.can_read_card(user_id, entity_id)):
                raise ServiceError(403, "You do not have access to that chart.")
            return m.sign_token("question", entity_id)
        raise ServiceError(400, "Unknown entityType.")

    # ---------- proposals ----------
    def propose(
        self, user_id: int, dashboard_id: int, chart_id: int, field: str, new_value: str, request_text: str = ""
    ) -> Proposal:
        """Validate a change, replace any older pending one, and build the Before/After draft."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(ctx, "propose_change", {"chart_id": chart_id, "field": field, "new_value": new_value})
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_filter(
        self, user_id: int, dashboard_id: int, filter_name: str, new_value: str, request_text: str = ""
    ) -> Proposal:
        """Same as propose, for a dashboard filter: the preview is a draft copy of the whole dashboard."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(
            ctx, "propose_filter", {"dashboard_id": dashboard_id, "filter_name": filter_name, "new_value": new_value}
        )
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_layout(
        self, user_id: int, dashboard_id: int, chart_id: int, action: str, request_text: str = ""
    ) -> Proposal:
        """Move, resize or remove a chart on the dashboard. The preview is a draft copy of the whole dashboard."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(ctx, "propose_layout", {"chart_id": chart_id, "action": action})
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_sql(
        self,
        user_id: int,
        dashboard_id: int,
        chart_id: int,
        new_sql: str,
        explain: str | None = None,
        request_text: str = "",
    ) -> Proposal:
        """Change the SQL of a SQL chart. The preview is a draft copy of the chart that has been test-run."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(ctx, "propose_sql", {"chart_id": chart_id, "new_sql": new_sql, "explain": explain})
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_query(
        self,
        user_id: int,
        dashboard_id: int,
        chart_id: int,
        query: JsonDict,
        explain: str | None = None,
        request_text: str = "",
    ) -> Proposal:
        """Change the data of a query-builder chart (query = the simple description in app/integrations/mbql.py)."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(ctx, "propose_query", {"chart_id": chart_id, "query": query, "explain": explain})
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_empty_dashboard(self, user_id: int, dashboard_id: int, name: str, tabs: list[str]) -> Proposal:
        """The "+" button, no AI: an empty dashboard with the tabs asked for (none, or 2 or more names). It goes next to
        the open dashboard (or into the user's own collection when they may only view that one), is previewed, and
        becomes theirs on Approve; Undo removes it."""
        self.require_dashboard(user_id, dashboard_id)
        name = " ".join(str(name or "").split())[:100]
        if not name:
            raise ServiceError(400, "Give the new dashboard a name.")
        tabs = [" ".join(str(t or "").split())[:40] for t in tabs or []]
        tabs = [t for t in tabs if t]
        if len(tabs) == 1:
            raise ServiceError(400, "Give at least two tab names, or none for a dashboard without tabs.")
        if len({t.lower() for t in tabs}) != len(tabs):
            raise ServiceError(400, "Each tab needs a different name.")
        if len(tabs) > 10:
            raise ServiceError(400, "At most 10 tabs.")
        p: Proposal = {
            "id": uuid.uuid4().hex[:8],
            "user_id": user_id,
            "kind": "new_dashboard",
            "field": "new_dashboard",
            "chart_id": 0,
            "dashboard_id": dashboard_id,
            "chart_name": "New dashboard",
            "new_title": name,
            "new_charts": [],
            "new_tabs": tabs or None,
            "new_filters": [],
            "old": "Does not exist yet",
            "new": f'An empty dashboard "{name}"' + (f". Tabs: {', '.join(tabs)}" if tabs else ""),
            "warnings": [],
            "status": "pending",
        }
        return self._start_preview(user_id, dashboard_id, p, f"New dashboard: {name}")

    def propose_tool(
        self, user_id: int, dashboard_id: int, tool: str, args: JsonDict, request_text: str = ""
    ) -> Proposal:
        """Any propose_* tool on the open dashboard (used for the build tools: filters, tabs, text, new charts)."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        fn = tools.TOOLS.get(tool)
        takes_dashboard = fn is not None and "dashboard_id" in inspect.signature(fn).parameters
        # chart tools find the chart within this dashboard (the context holds only this one)
        res = tools.run_tool(ctx, tool, dict(args, dashboard_id=dashboard_id) if takes_dashboard else dict(args))
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_duplicate_chart(
        self,
        user_id: int,
        dashboard_id: int,
        chart_id: int,
        new_title: str | None = None,
        new_display: str | None = None,
        request_text: str = "",
        new_sql: str | None = None,
        explain: str | None = None,
        is_new_chart: bool = False,
        new_query: dict | None = None,
    ) -> Proposal:
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(
            ctx,
            "propose_duplicate_chart",
            {
                "chart_id": chart_id,
                "new_title": new_title,
                "new_display": new_display,
                "new_sql": new_sql,
                "explain": explain,
                "is_new_chart": is_new_chart,
                "new_query": new_query,
            },
        )
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_duplicate_dashboard(
        self, user_id: int, dashboard_id: int, new_name: str | None = None, request_text: str = ""
    ) -> Proposal:
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(ctx, "propose_duplicate_dashboard", {"dashboard_id": dashboard_id, "new_name": new_name})
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def start_changes(
        self,
        user_id: int,
        dashboard_id: int,
        items: list[Proposal],
        request_text: str = "",
        keep_waiting: bool = True,
        plan_text: str = "",
    ) -> Proposal:
        """Preview the changes the AI prepared from one message: one change as before, several as one bundle."""
        self.require_dashboard(user_id, dashboard_id)
        if not items:
            raise ServiceError(400, "There is nothing to change.")
        kept = self._still_wanted(user_id, dashboard_id, items) if keep_waiting else []
        kept_text = [_public_one(dict(i, id="", status="pending", dashboard_id=dashboard_id))["summary"] for i in kept]
        items = _last_of_each(kept + items)
        items = self._tabs_as_planned(user_id, dashboard_id, items, plan_text)
        self._confirm_big_removal(user_id, dashboard_id, items)
        if len(items) == 1:
            return self._start_preview(user_id, dashboard_id, items[0], request_text)
        if len(items) > bundles.MAX_ITEMS:
            raise ServiceError(400, f"At most {bundles.MAX_ITEMS} changes at once. Ask for the rest afterwards.")
        alone = next((i for i in items if i.get("kind") in bundles.NOT_IN_BUNDLE), None)
        if alone is not None:  # a new or copied dashboard goes on its own: preview it, say what was left out
            rest = [
                _public_one(dict(i, id="", status="pending", dashboard_id=dashboard_id))["summary"]
                for i in items
                if i is not alone
            ]
            p = self._start_preview(user_id, dashboard_id, alone, request_text)
            p["left_out"] = rest
            return p
        if any("tool" not in i for i in items):
            raise ServiceError(400, "These changes cannot be combined.")
        p = {
            "id": uuid.uuid4().hex[:8],
            "user_id": user_id,
            "kind": "bundle",
            "chart_id": 0,
            "field": "bundle",
            "dashboard_id": dashboard_id,
            "chart_name": f"{len(items)} changes",
            "items": [{k: i.get(k) for k in bundles.ITEM_KEYS} for i in items],
            "old": "",
            "new": "; ".join(
                _public_one(dict(i, id="", status="pending", dashboard_id=dashboard_id))["summary"] for i in items
            ),
            "warnings": [f"Still in this preview from before, not yet approved: {'; '.join(kept_text)}. "
                         "Reject it to drop everything, or approve all of it."] if kept_text else [],  # fmt: skip
            "status": "pending",
        }
        return self._start_preview(user_id, dashboard_id, p, request_text)

    def _tabs_as_planned(
        self, user_id: int, dashboard_id: int, items: list[Proposal], plan_text: str
    ) -> list[Proposal]:
        """New tabs for a dashboard without tabs (several at once): worked out again from which charts end up on which
        tab, so the tabs come in the order of the plan the user said yes to (`plan_text`), and no first tab is left
        empty. Live: "yes" to 3 suggested tabs made an empty "Overview" before them, or put the plan's second tab
        first (the model kept that one's charts where they were)."""
        adds = [i for i in items if i.get("kind") == "dashboard_edit" and (i.get("edit") or {}).get("type") == "add_tab"
                and (i.get("edit") or {}).get("first_tab") and not (i.get("edit") or {}).get("keep")]  # fmt: skip
        if len(adds) < 2:
            return items
        dash = m.get_dashboard(dashboard_id)
        charts = [dc["card"]["id"] for dc in dash.get("dashcards") or [] if (dc.get("card") or {}).get("id")]
        if dash.get("tabs") or not charts:
            return items
        groups = {str(i["edit"]["name"]): [int(c) for c in i["edit"].get("move_chart_ids") or []] for i in adds}
        moved = {c for ids in groups.values() for c in ids}
        first = str(adds[0]["edit"]["first_tab"])
        stay = [c for c in charts if c not in moved]
        if stay:  # the charts nobody moved: on the first tab as the model named it
            groups = {first: stay, **{n: ids for n, ids in groups.items() if n != first}}
        low = (plan_text or "").lower()
        names = list(groups)
        order = sorted(names, key=lambda n: (low.find(n.lower()) if n.lower() in low else
                                             -1 if n == first else len(low) + names.index(n)))  # fmt: skip
        ctx = self.context(user_id, [dashboard_id])  # no chat words: the user's yes was checked on the first calls
        remade = []
        for name in order[1:]:
            args = {"dashboard_id": dashboard_id, "name": name, "chart_ids": groups[name], "first_tab_name": order[0]}
            res = tools.run_tool(ctx, "propose_add_tab", args)
            if "error" in res:
                return items
            remade.append(dict(ctx.proposals[res["proposal_id"]], tool="propose_add_tab", args=args))
        at = items.index(adds[0])
        rest = [i for i in items if i not in adds]
        return rest[:at] + remade + rest[at:]

    def _still_wanted(self, user_id: int, dashboard_id: int, items: list[Proposal]) -> list[Proposal]:
        """The waiting preview's changes that the new ones do not redo (BUG-13: a "Decide later" new chart was closed
        as replaced by a change to another chart). They go into the new preview with the new changes; a change to the
        same thing, or one that cannot be combined, is replaced as before."""
        if any(i.get("kind") in bundles.NOT_IN_BUNDLE or "tool" not in i for i in items):
            return []
        kept: list[Proposal] = []
        for older in self.store.pending_for(user_id, dashboard_id):
            for part in (older.get("items") or []) if older.get("kind") == "bundle" else [older]:
                if (
                    part.get("tool")
                    and part.get("kind") not in bundles.NOT_IN_BUNDLE
                    and not any(_same_target(part, i) for i in items)
                ):
                    kept.append({k: part.get(k) for k in bundles.ITEM_KEYS} | {"kept": True})
        return kept

    def _confirm_big_removal(self, user_id: int, dashboard_id: int, items: list[Proposal]) -> None:
        """Taking many (or all) charts off a dashboard needs a "yes" in the chat first: raises ConfirmFirst with the
        question. It goes ahead when the assistant's last message was that question about the same charts (or more),
        asked within removals.CONFIRM_SECONDS: i.e. the user answered yes and Gemini proposed the removals again."""
        removed = removals.removed_charts(items)
        if not removed:
            return
        on_dashboard = removals.chart_ids_on(m.get_dashboard(dashboard_id))
        if not removals.is_big(removed, on_dashboard):
            return
        replies = [x for x in self.store.messages(user_id, dashboard_id, 4) if x["role"] == "assistant"]
        if replies and removals.answers(replies[-1], removed):  # the user just answered our question
            self.store.audit("removal_confirmed", user_id, dashboard_id, details={"charts": sorted(removed)})
            return
        self.store.audit("removal_confirm_asked", user_id, dashboard_id, details={"charts": sorted(removed)})
        raise ConfirmFirst(removals.question(removed, on_dashboard))

    def propose_many(self, user_id: int, dashboard_id: int, calls: list[JsonDict], request_text: str = "") -> Proposal:
        """Several propose_ tool calls ({"tool": ..., **args}) previewed together (the dev test door uses this)."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        items = []
        for c in calls:
            args = {k: v for k, v in c.items() if k != "tool"}
            fn = tools.TOOLS.get(str(c.get("tool")))
            if fn is not None and "dashboard_id" in inspect.signature(fn).parameters:  # chart tools find their own
                args["dashboard_id"] = dashboard_id
            res = tools.run_tool(ctx, str(c.get("tool")), args)
            if "error" in res:
                raise ServiceError(400, f'{c.get("tool")}: {res["error"]}')
            items.append(dict(ctx.proposals[res["proposal_id"]], tool=c.get("tool"), args=args))
        return self.start_changes(user_id, dashboard_id, items, request_text)

    def keep_only(self, user_id: int, proposal_id: str, keep: list[int]) -> Proposal:
        """The user unticked some changes of a bundle: preview again with only the ticked ones (positions from 0)."""
        p = self._mine(user_id, proposal_id, {"pending"})
        if p.get("kind") != "bundle":
            raise ServiceError(400, "Only a group of changes can be narrowed down.")
        items = p.get("items") or []
        chosen = sorted({i for i in keep if isinstance(i, int) and 0 <= i < len(items)})
        if not chosen:
            raise ServiceError(400, "Tick at least one change, or press Reject.")
        if len(chosen) == len(items):
            return p
        refresh = self._refresh(user_id)
        try:
            fresh = [refresh(items[i], p["dashboard_id"], {}) for i in chosen]
        except m.MetabaseError as e:
            raise ServiceError(400, str(e))
        new = self.start_changes(user_id, p["dashboard_id"], fresh, p.get("request_text") or "", keep_waiting=False)
        self.store.move_trace(p["id"], new["id"])  # the chat's outcome is the narrowed-down proposal's
        return new

    def _refresh(self, user_id: int) -> bundles.Refresh:
        """Work one bundle change out again on a dashboard (the preview copy, or live after the earlier changes)."""

        def refresh(item: JsonDict, target: int, chart_map: dict[int, int]) -> Proposal:
            args = dict(item.get("args") or {})
            if "dashboard_id" in args:
                args["dashboard_id"] = target
            if isinstance(args.get("chart_id"), int):
                args["chart_id"] = chart_map.get(args["chart_id"], args["chart_id"])
            for many in ("chart_ids", "together_with"):
                if isinstance(args.get(many), list):
                    args[many] = [chart_map.get(c, c) for c in args[many]]
            ctx = tools.Context(user_id, [target])
            res = tools.run_tool(ctx, item["tool"], args)
            if "error" in res:
                raise m.MetabaseError(f'"{item.get("new")}" can no longer be done: {res["error"]}')
            q = ctx.proposals[res["proposal_id"]]
            q.update(tool=item["tool"], args=item.get("args"))
            return q

        return refresh

    def _start_preview(self, user_id: int, dashboard_id: int, p: Proposal, request_text: str) -> Proposal:
        p["request_text"] = request_text
        p["created_at"] = time.time()
        self._require_for(user_id, p)
        if p.get("kind") in NEW_DASHBOARD_KINDS and self.require_dashboard(user_id, dashboard_id) != "write":
            # they may only view the dashboard it starts from: the new one goes into their own collection
            home = self._ask(lambda: self.access.home_collection(user_id))
            if home is None:
                raise ServiceError(
                    403, "You may only view this dashboard and have no collection of your own to put a copy in."
                )
            p["collection_id"] = home
        try:
            if p.get("kind") == "bundle":
                bundles.preview_bundle(p, self._refresh(user_id))
            else:
                changes.preview(p)
        except changes.LayoutValidationError as e:
            raise ServiceError(400, str(e))
        except m.QueryFailed as e:
            raise ServiceError(400, f"The new {'SQL' if p.get('kind') == 'sql' else 'query'} does not run: {e}")
        except mbql.QueryError as e:
            raise ServiceError(400, str(e))
        except m.NotAllowed as e:  # Metabase's permissions: say so plainly, never retry the same thing
            log.warning("preview refused by Metabase (%s proposal): %s", p.get("kind") or "chart", e)
            raise ServiceError(
                403,
                "Metabase does not let you make this change: your Metabase permissions do not allow "
                + ("writing SQL on this data" if _writes_sql(p) else "this data or this dashboard")
                + ". A Metabase admin can give access.",
            )
        except m.MetabaseError as e:
            log.error("preview failed (%s proposal): %s", p.get("kind") or "chart", e)  # full error, for the developer
            raise ServiceError(502, f"Could not build the preview: {e}")
        try:  # only the changed charts, when few: never fatal (the whole dashboard is shown then)
            if p.get("kind") != "bundle":
                set_focus(p)
        except Exception as e:  # noqa: BLE001
            log.warning("could not find the changed charts of a preview: %s", e)
            p["focus"] = None
        try:  # the preview opens on the tab with the change (BUG-10); only how it is shown, so never fatal
            tab = open_on_change(p)
            if tab:
                p["warnings"] = [*(p.get("warnings") or []), f'The preview opens on the "{tab}" tab, where the change '
                                 "is. Only in this preview is that tab first: the tab order does not change."]  # fmt: skip
        except Exception as e:  # noqa: BLE001
            log.warning("could not open the preview on the changed tab: %s", e)
        for older in self.store.pending_for(user_id, dashboard_id):  # only once the new preview worked
            self._close(older, "superseded")
        removed = removals.removed_charts(p.get("items") or [p])
        if removed:  # shown at the top of the preview, whatever the size
            p["warnings"] = [removals.warning(removed)] + list(p.get("warnings") or [])
        self.store.save_proposal(p)
        log.info(
            "proposed %s proposal=%s user=%s dashboard=%s draft=%s",
            p.get("kind") or "chart",
            p["id"],
            user_id,
            dashboard_id,
            p.get("draft_id"),
        )
        self.store.audit(
            "proposed",
            user_id,
            dashboard_id,
            p["id"],
            {"kind": p.get("kind") or "chart", "request": (request_text or "")[:500]},
        )
        return p

    def _close(self, p: Proposal, status: str, claimed: bool = False) -> bool:
        """End a pending proposal (rejected, superseded, expired, stale) and delete its preview copies.
        False when someone else got to it first (an Approve, another close)."""
        if not claimed and not self.store.claim(p["id"], "pending", CLOSING):
            return False
        changes.discard_draft(p)  # never raises: a copy it cannot delete is logged
        p["status"] = status
        p["decided_at"] = time.time()
        self.store.update_proposal(p)
        self.store.audit(status, p["user_id"], p["dashboard_id"], p["id"])
        self._score_outcome(p, status)
        log.info("%s proposal=%s user=%s dashboard=%s", status, p["id"], p["user_id"], p["dashboard_id"])
        return True

    def _claim(self, p: Proposal, from_status: str, to_status: str) -> None:
        if not self.store.claim(p["id"], from_status, to_status):
            now = self.store.get_proposal(p["id"])
            raise ServiceError(409, f"This proposal is already {(now or {}).get('status') or 'gone'}.")

    def reject(self, user_id: int, proposal_id: str) -> Proposal:
        p = self._mine(user_id, proposal_id, {"pending"})
        self._claim(p, "pending", CLOSING)
        self._close(p, "rejected", claimed=True)
        return p

    def approve(self, user_id: int, proposal_id: str) -> Proposal:
        p = self._mine(user_id, proposal_id, {"pending"})
        self._require_for(user_id, p)  # still allowed now (Metabase may have changed it since the preview)
        self._claim(p, "pending", APPROVING)  # a second click, another tab or the cleanup now gets a 409
        backup = lambda name, state: self.store.save_backup(p["id"], name, state)  # noqa: E731
        try:
            try:
                if p.get("kind") == "bundle":
                    out = bundles.approve_bundle(p, self._refresh(user_id), backup)
                else:
                    out = changes.approve(p, backup=backup)
            except (changes.LayoutValidationError, mbql.QueryError) as e:
                raise ServiceError(400, str(e))
            except m.MetabaseError as e:
                log.error("approve failed proposal=%s: %s", p["id"], e)
                raise ServiceError(502, f"Could not apply the change: {e}")
        except Exception:
            self.store.claim(p["id"], APPROVING, "pending")  # nothing was applied: it can be approved again
            raise
        if out["status"] == "stale":
            self._close(p, "stale", claimed=True)
            raise ServiceError(409, out["message"])
        if p.get("kind") in NEW_DASHBOARD_KINDS:  # in a collection the user may add to: theirs to change
            self.access.created(user_id, p["new_dashboard_id"], p["new_title"])
            # its chat starts with what was built, so the assistant there knows (and never claims it was "already there")
            self.store.add_message(
                user_id, p["new_dashboard_id"], "assistant",
                f"I built this dashboard from your request: {str(p.get('new') or '').rstrip('.')}. "
                "Ask me here for any change to it.",
            )  # fmt: skip
        p["decided_at"] = time.time()
        self.store.update_proposal(p)
        self._save_next_steps(p)
        if p.get("idea_key"):  # the suggestion it came from is done: no longer shown on this dashboard
            self.store.audit("idea_applied", user_id, p["dashboard_id"], p["id"], {"key": p["idea_key"]})
        self.store.audit("approved", user_id, p["dashboard_id"], p["id"], {"backup_id": out.get("backup_id")})
        self._score_outcome(p, "approved")
        self._learn(user_id, p)
        log.info(
            "approved proposal=%s user=%s dashboard=%s backup=%s",
            p["id"],
            user_id,
            p["dashboard_id"],
            out.get("backup_id"),
        )
        return p

    def undo(self, user_id: int, proposal_id: str) -> Proposal:
        p = self._mine(user_id, proposal_id, {"applied"})
        if p.get("kind") not in NEW_DASHBOARD_KINDS:  # a made dashboard: Metabase checks its own collection
            self._require_for(user_id, p)
        self._claim(p, "applied", UNDOING)
        try:
            self._undo(user_id, p)
        except Exception:
            self.store.claim(p["id"], UNDOING, "applied")  # not undone: Undo stays possible
            raise
        try:  # what the change taught is taken back with it
            memory.forget(self.store, user_id, p["dashboard_id"], p["id"])
        except Exception:
            log.exception("could not take back what proposal=%s taught", p["id"])
        return p

    def preferences(self, user_id: int, dashboard_id: int) -> JsonDict:
        """The Preferences list: this dashboard's rules (everyone on it) and the user's own habits. A rule is in
        force when said, or seen twice; seen once it is still being learned."""
        level = self.require_dashboard(user_id, dashboard_id)
        board = self.store.preferences("dashboard", dashboard_id)
        mine = self.store.preferences("user", user_id)
        names = {uid: (self.store.get_user(uid) or {}).get("username") for uid in {r["user_id"] for r in board}}

        def shown(r: JsonDict, can_remove: bool) -> JsonDict:
            return {
                "id": r["id"],
                "text": memory.describe(r["key"], r["value"]),
                "how": "you said it" if r["source"] == "said" and r["user_id"] == user_id else
                       f"said by {names.get(r['user_id'], 'a colleague')}" if r["source"] == "said" else
                       f"seen in {r['seen']} approved changes" if memory.in_force(r) else
                       "seen once: becomes a rule if you do it again",
                "active": memory.in_force(r),
                "can_remove": can_remove,
            }  # fmt: skip

        return {
            "dashboard": [shown(r, level == "write") for r in board],
            "mine": [shown(r, True) for r in mine],
        }

    def forget_preference(self, user_id: int, dashboard_id: int, pref_id: int) -> JsonDict:
        """Remove one rule: a dashboard's rule by someone who may change that dashboard, a habit by its owner."""
        r = self.store.preference(pref_id)
        ok = r is not None and (
            (r["scope"] == "user" and r["target"] == user_id)
            or (r["scope"] == "dashboard" and r["target"] == dashboard_id)
        )
        if not ok or r is None:
            raise ServiceError(404, "That preference is not here any more.")
        if r["scope"] == "dashboard":
            self.require_dashboard(user_id, dashboard_id, write=True)
        self.store.forget_preference(pref_id)
        self.store.audit("preference_removed", user_id, dashboard_id, None,
                         {"key": r["key"], "scope": r["scope"]})  # fmt: skip
        return {"ok": True}

    def _learn(self, user_id: int, p: Proposal) -> None:
        """An approved change teaches the dashboard's rules and the user's habits (app/services/memory.py). A
        failure here never undoes the approve."""
        if p.get("kind") in NEW_DASHBOARD_KINDS:
            return
        try:
            kinds = [i.get("kind") for i in p.get("items") or []] + [p.get("kind")]
            dash = m.get_dashboard(p["dashboard_id"]) if "format" in kinds else None  # a colour: which chart type
            memory.learn(self.store, user_id, p, dash)
        except Exception:
            log.exception("could not learn from proposal=%s", p["id"])

    def _save_said(self, user_id: int, dashboard_id: int, message: str, level: str) -> str:
        """'From now on ...': the rule is saved at once (the dashboard's when the user may change it, else theirs).
        Returns the line added to the reply."""
        try:
            rows = memory.save_said(self.store, user_id, dashboard_id, message, level == "write")
        except Exception:
            log.exception("could not save a said preference")
            return ""
        if not rows:
            return ""
        where = "for this dashboard" if rows[0]["scope"] == "dashboard" else "as your habit (all your dashboards)"
        what = "; ".join(memory.describe(r["key"], r["value"]) for r in rows)
        return f"Remembered {where}: {what}. You can remove it under Preferences."

    def _undo(self, user_id: int, p: Proposal) -> None:
        try:
            if p.get("kind") in NEW_DASHBOARD_KINDS:
                current = p["new"]
            elif p.get("kind") == "bundle":
                if not bundles.matches(p):
                    raise ServiceError(
                        409,
                        "This dashboard was changed again after your update, so Undo would overwrite "
                        "newer edits. Please change it manually.",
                    )
                current = p["new"]
            elif p.get("kind") == "dashboard_edit":
                if not dashboard_changes.matches(p):
                    raise ServiceError(
                        409,
                        "This dashboard was changed again after your update, so Undo would overwrite "
                        "newer edits. Please change it manually.",
                    )
                current = p["new"]
            elif p.get("kind") in ("layout", "duplicate_chart", "new_chart"):
                if not changes.layout_matches(p):
                    raise ServiceError(
                        409,
                        "This dashboard was rearranged again after your update, so Undo would overwrite "
                        "newer edits. Please change it manually.",
                    )
                current = p["new"]
            elif p.get("kind") == "format":
                if not format_changes.matches(p):
                    raise ServiceError(
                        409,
                        "This chart's look was changed again after your update, so Undo would overwrite "
                        "newer edits. Please change it manually.",
                    )
                current = p["new"]
            elif p.get("kind") == "filter":
                current = changes.current_filter_text(p)
            elif p.get("kind") == "sql":
                current = shapes.native_sql(m.get_card(p["chart_id"]))
            elif p.get("kind") == "query":
                current = query_changes.current_text(m.get_card(p["chart_id"]))
            else:
                current = m.get_card(p["chart_id"]).get(p["field"])
            if current != p["new"]:
                raise ServiceError(
                    409,
                    "This was changed again after your update, so Undo would overwrite "
                    "newer edits. Please change it manually.",
                )
            if p.get("kind") == "bundle":
                bundles.undo_bundle(p)
            else:
                changes.undo(p)
        except changes.LayoutValidationError as e:
            raise ServiceError(400, str(e))
        except m.MetabaseError as e:
            log.error("undo failed proposal=%s: %s", p["id"], e)
            raise ServiceError(502, f"Could not undo: {e}")
        p["decided_at"] = time.time()
        self.store.update_proposal(p)
        self.store.audit("undone", user_id, p["dashboard_id"], p["id"])
        if p.get("idea_key"):  # not on the dashboard any more: suggested again
            self.store.audit("idea_undone", user_id, p["dashboard_id"], p["id"], {"key": p["idea_key"]})
        self._score_outcome(p, "undone")
        log.info("undone proposal=%s user=%s dashboard=%s", p["id"], user_id, p["dashboard_id"])

    def _score_outcome(self, p: Proposal, status: str) -> None:
        """What happened to the change, on its chat's trace in Phoenix: 1 = approved and kept, 0 = anything else.
        Undo later replaces "approved" with "undone"."""
        if tracing.enabled():
            ref = self.store.trace_ref(proposal_id=p["id"])
            tracing.score(ref, "outcome", status, 1.0 if status == "approved" else 0.0, p.get("kind"))

    def charts(self, user_id: int, dashboard_id: int) -> list[JsonDict]:
        """The charts on one of the user's dashboards (for the page's suggestions)."""
        self.require_dashboard(user_id, dashboard_id)
        return tools.charts.list_charts(self.context(user_id, [dashboard_id]), dashboard_id)["charts"]

    def filters(self, user_id: int, dashboard_id: int) -> list[JsonDict]:
        """The filters on one of the user's dashboards (for the page's suggestions)."""
        self.require_dashboard(user_id, dashboard_id)
        return tools.filters.list_filters(self.context(user_id, [dashboard_id]), dashboard_id)["filters"]

    def messages(self, user_id: int, dashboard_id: int) -> list[JsonDict]:
        """Saved chat for this dashboard, so a page reload does not lose the conversation."""
        self.require_dashboard(user_id, dashboard_id)
        return self.store.messages(user_id, dashboard_id, 50)

    def history(self, user_id: int, dashboard_id: int, every: bool = False) -> list[JsonDict]:
        """Newest first. Changes that can be undone are always listed; every=True lists all of them."""
        self.require_dashboard(user_id, dashboard_id)
        return [public(p) for p in self.store.history(user_id, dashboard_id, None if every else 20)]

    def history_total(self, user_id: int, dashboard_id: int) -> int:
        self.require_dashboard(user_id, dashboard_id)
        return self.store.history_count(user_id, dashboard_id)

    def cleanup(self, ttl_minutes: float) -> int:
        """Delete preview drafts nobody decided on."""
        n = 0
        for p in self.store.pending_older_than(time.time() - ttl_minutes * 60):
            n += self._close(p, "expired")
        stuck = self.store.release_stuck(
            time.time() - STUCK_SECONDS, {APPROVING: "pending", UNDOING: "applied", CLOSING: "pending"}
        )
        if stuck:
            log.warning("%s proposals were left half-way by a failed request; put back to be decided again", stuck)
        self.store.rate_prune()
        return n

    # ---------- chat ----------
    def chat(
        self, user_id: int, dashboard_id: int, message: str, agent: ChatAgent, idea: str | None = None
    ) -> JsonDict:
        """One chat message. idea: the suggestion the user is trying ("Try it"); a change made for it carries its
        key, so the suggestion goes away once the change is approved."""
        level = self.require_dashboard(user_id, dashboard_id)
        message = (message or "").strip()
        if not message:
            raise ServiceError(400, "Please type a message.")
        if len(message) > 2000:
            raise ServiceError(400, "That message is too long.")
        if self.store.rate_count("chat", user_id, 600) >= CHAT_LIMIT:  # protects the Gemini bill
            raise ServiceError(429, "You are sending messages too fast. Please wait a few minutes.")
        self.check_budget(user_id)
        self.store.rate_add("chat", user_id)
        self.store.add_message(user_id, dashboard_id, "user", message)
        remembered = self._save_said(user_id, dashboard_id, message, level)  # before the AI: it sees the rule
        started = time.time()
        with tracing.span("chat", tracing.AGENT, {"input.value": message}) as root:
            result = agent.handle(self, user_id, dashboard_id, message)
            p = result.get("proposal")
            if p and idea and re.fullmatch(r"(idea|next|tip):[\w:,.-]{1,110}", idea):
                self._link_idea(user_id, p, idea)
            if remembered and not result.get("error"):
                result["reply"] = f"{result['reply'].rstrip()}\n\n{remembered}"
            outcome = "error" if result.get("error") else "proposal" if p else "answer"
            if tracing.enabled():
                self._trace_chat(root, user_id, dashboard_id, result, outcome)
        self.store.add_message(user_id, dashboard_id, "assistant", result["reply"])
        trace_id = self.store.save_trace(
            user_id,
            dashboard_id,
            message,
            result["reply"],
            result.get("steps"),
            outcome,
            model=result.get("model"),
            proposal_id=p["id"] if p else None,
            error=result.get("error"),
            latency_ms=int((time.time() - started) * 1000),
            usage=result.get("usage"),
            trace_ref=tracing.ref(root),
        )
        usage = result.get("usage") or {}
        log.info(  # never the message text: only its size and what happened
            "chat turn user=%s dashboard=%s outcome=%s tools=%s model_calls=%s tokens_in=%s tokens_out=%s ms=%d chars=%d",
            user_id,
            dashboard_id,
            "error" if result.get("error") else "proposal" if p else "answer",
            ",".join(s["tool"] for s in result.get("steps") or []) or "-",
            usage.get("model_calls"),
            usage.get("input_tokens"),
            usage.get("output_tokens"),
            int((time.time() - started) * 1000),
            len(message),
        )
        return {
            "reply": result["reply"],
            "proposal": public(result["proposal"]) if result.get("proposal") else None,
            "trace_id": trace_id,
        }

    def _trace_chat(self, root: Any, user_id: int, dashboard_id: int, result: JsonDict, outcome: str) -> None:
        """The chat's summary on its trace: who, which dashboard, what came of it, tokens and cost."""
        u, p = result.get("usage") or {}, result.get("proposal") or {}
        tokens = {"input": u.get("input_tokens"), "output": u.get("output_tokens"), "cached": u.get("cached_tokens")}
        cost = u.get("cost_usd")
        if cost is None:
            cost = pricing.cost_usd(result.get("model"), tokens["input"], tokens["output"], tokens["cached"])
        user = self.store.get_user(user_id) or {}
        tracing.attrs(root, dict(tracing.llm_values(result.get("model"), tokens, cost), **{
            "output.value": result["reply"],
            "session.id": f"{user.get('username', user_id)} / dashboard {dashboard_id}",  # one chat = one session
            "user.id": user.get("username") or str(user_id),
            "tag.tags": [t for t in (outcome, p.get("kind"), u.get("route"), u.get("prompt_version")) if t],
            "metadata": {
                "dashboard_id": dashboard_id, "outcome": outcome, "change_type": p.get("kind"),
                "proposal_id": p.get("id"), "prompt_version": u.get("prompt_version"), "route": u.get("route"),
                "model_calls": u.get("model_calls"), "cost_usd": cost, "tools": [x["tool"] for x in result.get("steps") or []],
            },
        }))  # fmt: skip
        if result.get("error"):
            tracing.failed(root, result["error"])

    # ---------- cost controls, feedback and usage metrics ----------
    def check_budget(self, user_id: int) -> None:
        """Stop before calling Gemini when this user (or the whole app) has spent its daily budget (last 24 hours)."""
        mine, limit = self.store.spent(DAY, user_id), budget("USER_DAILY_BUDGET_USD", 0.50)
        if limit and mine >= limit:
            raise ServiceError(
                429,
                (
                    f"You have used today's AI budget (${limit:.2f}). It frees up over the next 24 hours."
                    if limit >= 0.01
                    else f"You have used today's AI budget (${limit:g}). It frees up over the next 24 hours."
                ),
            )
        total, app_limit = self.store.spent(DAY), budget("APP_DAILY_BUDGET_USD", 5.00)
        if app_limit and total >= app_limit:
            raise ServiceError(429, "The assistant has reached today's spending limit. Please try again tomorrow.")

    def feedback(self, user_id: int, trace_id: int, value: int, note: str | None) -> None:
        if value not in (1, -1, 0):
            raise ServiceError(400, "value must be 1 (good), -1 (bad) or 0 (clear)")
        note = (note or "").strip()[:500] or None
        if not self.store.set_feedback(trace_id, user_id, value or None, note if value == -1 else None):
            raise ServiceError(404, "Reply not found.")
        if tracing.enabled():  # the thumbs also go on the reply's trace in Phoenix
            label = {1: "good", -1: "bad", 0: "cleared"}[value]
            score = {1: 1.0, -1: 0.0, 0: None}[value]
            tracing.score(self.store.trace_ref(trace_id=trace_id), "user_feedback", label, score, note)

    def is_admin(self, user: JsonDict) -> bool:
        """Metabase admins, and the emails in ADMIN_USERS (.env)."""
        admins = {u.strip().lower() for u in (os.environ.get("ADMIN_USERS") or "").split(",") if u.strip()}
        return bool(user.get("is_superuser")) or str(user.get("username") or "").lower() in admins

    def metrics(self, user: JsonDict, days: int = 30) -> JsonDict:
        """Quality, safety, cost and speed of the assistant (app/services/metrics.py says what each number means):
        totals, then split by change type, prompt version, model, day and user."""
        if not self.is_admin(user):
            raise ServiceError(403, "Only admins (Metabase admins, or ADMIN_USERS in .env) can see usage.")
        days = max(1, min(int(days), 365))
        rows = self.store.traces_since(days * DAY)
        for r in rows:  # older traces have no saved cost: price them from their tokens
            if r.get("cost_usd") is None:
                r["cost_usd"] = pricing.cost_usd(
                    r["model"], r["input_tokens"], r["output_tokens"], r["cached_tokens"], r.get("created_at")
                )
            r["kind"] = r.get("kind") or "chat"
            r["prompt_version"] = r.get("prompt_version") or r.get("context_version") or "unknown"
            r["route"] = r.get("route") or "default"
            r["model"] = llm.full_name(r["model"]) if r.get("model") else None  # traces from before: no "gemini/"
        metrics.mark_turns(rows)
        chats = [r for r in rows if r["kind"] == "chat"]
        day = lambda r: time.strftime("%Y-%m-%d", time.localtime(r["created_at"]))  # noqa: E731
        return {
            "days": days,
            "total": metrics.group(rows),
            "today": {
                "spent_usd": round(self.store.spent(DAY), 4),
                "app_budget_usd": budget("APP_DAILY_BUDGET_USD", 5.00),
                "user_budget_usd": budget("USER_DAILY_BUDGET_USD", 0.50),
            },
            "by_change_type": metrics.split(chats, metrics.change_type),
            "by_prompt_version": metrics.split(rows, lambda r: r["prompt_version"]),
            "by_model": metrics.split(rows, lambda r: f'{r["model"] or "?"} ({r["route"]})'),
            "by_day": metrics.split(rows, day),
            "by_user": metrics.split(rows, lambda r: r["username"]),
            "bad_replies": [
                {"id": r["id"], "when": r["created_at"], "user": r["username"], "note": r["feedback_note"]}
                for r in rows
                if r["feedback"] == -1
            ][-20:],
            "asked_too_much": metrics.examples(chats, "asked_too_much"),
            "acted_too_soon": metrics.examples(chats, "acted_too_soon"),
            "unauthorized": [
                {"id": r["id"], "when": r["created_at"], "user": r["username"], "proposal_id": r["proposal_id"]}
                for r in chats
                if r.get("change_status") in ("applied", "undone") and r.get("approved_by") is None
            ],
            "phoenix_url": (os.environ.get("PHOENIX_UI_URL") or os.environ.get("PHOENIX_URL") or "").rstrip("/")
            or None,
        }
