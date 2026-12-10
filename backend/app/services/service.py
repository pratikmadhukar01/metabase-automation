"""All the product rules in plain Python (no web framework), so they can be tested on their own.

The web layer (app.py) only turns requests into calls to this class.
"""

import time

from app import changes
from app.ai import tools
from app.core import security
from app.integrations import metabase as m
from app.integrations import shapes

CHAT_LIMIT = 30  # chat messages per user per 10 minutes
LOGIN_LIMIT = 5  # failed logins per username per minute, then locked for that minute
FIELD_LABEL = {
    "display": "chart type",
    "name": "title",
    "description": "description",
    "filter": "dashboard filter",
    "layout": "layout",
    "duplicate": "copy",
    "sql": "SQL query",
}


class ServiceError(Exception):
    """An error with an HTTP-style status the web layer can pass on."""

    def __init__(self, status, message):  # noqa: B042  (str(error) is the plain message on purpose)
        super().__init__(message)
        self.status = status
        self.message = message


def public(p):
    """What the front end is allowed to see about a proposal."""
    label = FIELD_LABEL.get(p["field"], p["field"])
    return {
        "id": p["id"],
        "kind": p.get("kind", "chart"),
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
        "new_dashboard_id": p.get("new_dashboard_id"),
        "explain": p.get("explain"),
        "new_sql": p.get("new_sql"),
        "summary": (
            f'{p.get("chart_name")}: {p.get("explain") or "the SQL query changes"}'
            if p.get("kind") == "sql"
            else (
                f'{p.get("chart_name")}: {p["new"]}'
                if p.get("kind") in ("duplicate_chart", "duplicate_dashboard")
                else (
                    f'{p.get("chart_name")}: "{p["old"]}" -> "{p["new"]}"'
                    if p.get("kind") in ("filter", "layout")
                    else f'{p.get("chart_name") or "Chart " + str(p["chart_id"])}: {label} "{p["old"]}" -> "{p["new"]}"'
                )
            )
        ),
    }


class Service:
    def __init__(self, store):
        self.store = store  # login failures and chat counts live in the database, so limits survive restarts

    # ---------- login ----------
    def login(self, username, password):
        if self.store.rate_count("login_fail", username, 60) >= LOGIN_LIMIT:
            self.store.audit("login_locked", details={"username": username[:100]})
            raise ServiceError(429, "Too many attempts. Please wait a minute.")
        user = self.store.get_user_by_name(username)
        ok = security.verify_password(password, user["password_hash"] if user else security.DUMMY_HASH)
        if not (user and ok) or user.get("disabled"):
            self.store.rate_add("login_fail", username)
            self.store.audit("login_failed", user_id=user["id"] if user else None, details={"username": username[:100]})
            raise ServiceError(401, "Wrong username or password.")
        self.store.rate_clear("login_fail", username)
        self.store.audit("login_ok", user_id=user["id"])
        return user

    # ---------- ownership ----------
    def dashboards(self, user_id):
        return self.store.user_dashboards(user_id)

    def require_dashboard(self, user_id, dashboard_id):
        if not self.store.owns_dashboard(user_id, dashboard_id):
            raise ServiceError(403, "You do not have access to that dashboard.")

    def context(self, user_id, dashboard_ids=None):
        ids = dashboard_ids if dashboard_ids is not None else [d["id"] for d in self.dashboards(user_id)]
        return tools.Context(user_id, ids)

    def _mine(self, user_id, proposal_id, allowed_status):
        p = self.store.get_proposal(proposal_id)
        if not p or p["user_id"] != user_id:  # same answer for "missing" and "not yours"
            raise ServiceError(404, "Proposal not found.")
        if p["status"] not in allowed_status:
            raise ServiceError(409, f"This proposal is already {p['status']}.")
        return p

    # ---------- embed tokens (called by the guest embed whenever it needs a new one) ----------
    def embed_token(self, user_id, entity_type, entity_id):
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
            if ("chart", entity_id) not in self.store.pending_drafts(user_id) and not self.context(user_id).owns_chart(
                entity_id
            ):
                raise ServiceError(403, "You do not have access to that chart.")
            return m.sign_token("question", entity_id)
        raise ServiceError(400, "Unknown entityType.")

    # ---------- proposals ----------
    def propose(self, user_id, dashboard_id, chart_id, field, new_value, request_text=""):
        """Validate a change, replace any older pending one, and build the Before/After draft."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(ctx, "propose_change", {"chart_id": chart_id, "field": field, "new_value": new_value})
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_filter(self, user_id, dashboard_id, filter_name, new_value, request_text=""):
        """Same as propose, for a dashboard filter: the preview is a draft copy of the whole dashboard."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(
            ctx, "propose_filter", {"dashboard_id": dashboard_id, "filter_name": filter_name, "new_value": new_value}
        )
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_layout(self, user_id, dashboard_id, chart_id, action, request_text=""):
        """Move, resize or remove a chart on the dashboard. The preview is a draft copy of the whole dashboard."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(ctx, "propose_layout", {"chart_id": chart_id, "action": action})
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_sql(self, user_id, dashboard_id, chart_id, new_sql, explain=None, request_text=""):
        """Change the SQL of a SQL chart. The preview is a draft copy of the chart that has been test-run."""
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(ctx, "propose_sql", {"chart_id": chart_id, "new_sql": new_sql, "explain": explain})
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_duplicate_chart(
        self,
        user_id,
        dashboard_id,
        chart_id,
        new_title=None,
        new_display=None,
        request_text="",
        new_sql=None,
        explain=None,
        is_new_chart=False,
    ):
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
            },
        )
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def propose_duplicate_dashboard(self, user_id, dashboard_id, new_name=None, request_text=""):
        self.require_dashboard(user_id, dashboard_id)
        ctx = self.context(user_id, [dashboard_id])
        res = tools.run_tool(ctx, "propose_duplicate_dashboard", {"dashboard_id": dashboard_id, "new_name": new_name})
        if "error" in res:
            raise ServiceError(400, res["error"])
        return self._start_preview(user_id, dashboard_id, ctx.proposals[res["proposal_id"]], request_text)

    def _start_preview(self, user_id, dashboard_id, p, request_text):
        p["request_text"] = request_text
        p["created_at"] = time.time()
        for older in self.store.pending_for(user_id, dashboard_id):
            self._close(older, "superseded")
        try:
            changes.preview(p)
        except changes.LayoutValidationError as e:
            raise ServiceError(400, str(e))
        except m.QueryFailed as e:
            raise ServiceError(400, f"The new SQL does not run: {e}")
        except m.MetabaseError as e:
            print(f"PREVIEW FAILED ({p.get('kind', 'chart')} proposal): {e}")  # full Metabase error, for the developer
            raise ServiceError(502, f"Could not build the preview: {e}")
        self.store.save_proposal(p)
        self.store.audit(
            "proposed",
            user_id,
            dashboard_id,
            p["id"],
            {"kind": p.get("kind") or "chart", "request": (request_text or "")[:500]},
        )
        return p

    def _close(self, p, status):
        try:
            changes.discard_draft(p)
        except m.MetabaseError:
            pass  # draft already gone; still close the proposal
        p["status"] = status
        p["decided_at"] = time.time()
        self.store.update_proposal(p)
        self.store.audit(status, p["user_id"], p["dashboard_id"], p["id"])

    def reject(self, user_id, proposal_id):
        p = self._mine(user_id, proposal_id, {"pending"})
        self._close(p, "rejected")
        return p

    def approve(self, user_id, proposal_id):
        p = self._mine(user_id, proposal_id, {"pending"})
        try:
            out = changes.approve(p, backup=lambda name, state: self.store.save_backup(p["id"], name, state))
        except changes.LayoutValidationError as e:
            raise ServiceError(400, str(e))
        except m.MetabaseError as e:
            raise ServiceError(502, f"Could not apply the change: {e}")
        if out["status"] == "stale":
            self._close(p, "stale")
            raise ServiceError(409, out["message"])
        if p.get("kind") == "duplicate_dashboard":  # the copy now belongs to this user
            self.store.add_dashboard(user_id, p["new_dashboard_id"], p["new_title"])
        p["decided_at"] = time.time()
        self.store.update_proposal(p)
        self.store.audit("approved", user_id, p["dashboard_id"], p["id"], {"backup_id": out.get("backup_id")})
        return p

    def undo(self, user_id, proposal_id):
        p = self._mine(user_id, proposal_id, {"applied"})
        try:
            if p.get("kind") == "duplicate_dashboard":
                current = p["new"]
            elif p.get("kind") in ("layout", "duplicate_chart"):
                if not changes.layout_matches(p):
                    raise ServiceError(
                        409,
                        "This dashboard was rearranged again after your update, so Undo would overwrite "
                        "newer edits. Please change it manually.",
                    )
                current = p["new"]
            elif p.get("kind") == "filter":
                current = changes.current_filter_text(p)
            elif p.get("kind") == "sql":
                current = shapes.native_sql(m.get_card(p["chart_id"]))
            else:
                current = m.get_card(p["chart_id"]).get(p["field"])
            if current != p["new"]:
                raise ServiceError(
                    409,
                    "This was changed again after your update, so Undo would overwrite "
                    "newer edits. Please change it manually.",
                )
            changes.undo(p)
        except changes.LayoutValidationError as e:
            raise ServiceError(400, str(e))
        except m.MetabaseError as e:
            raise ServiceError(502, f"Could not undo: {e}")
        if p.get("kind") == "duplicate_dashboard":
            self.store.remove_dashboard(user_id, p["new_dashboard_id"])
        p["decided_at"] = time.time()
        self.store.update_proposal(p)
        self.store.audit("undone", user_id, p["dashboard_id"], p["id"])
        return p

    def charts(self, user_id, dashboard_id):
        """The charts on one of the user's dashboards (for the page's suggestions)."""
        self.require_dashboard(user_id, dashboard_id)
        return tools.charts.list_charts(self.context(user_id, [dashboard_id]), dashboard_id)["charts"]

    def filters(self, user_id, dashboard_id):
        """The filters on one of the user's dashboards (for the page's suggestions)."""
        self.require_dashboard(user_id, dashboard_id)
        return tools.filters.list_filters(self.context(user_id, [dashboard_id]), dashboard_id)["filters"]

    def messages(self, user_id, dashboard_id):
        """Saved chat for this dashboard, so a page reload does not lose the conversation."""
        self.require_dashboard(user_id, dashboard_id)
        return self.store.messages(user_id, dashboard_id, 50)

    def history(self, user_id, dashboard_id):
        self.require_dashboard(user_id, dashboard_id)
        return [public(p) for p in self.store.history(user_id, dashboard_id)]

    def cleanup(self, ttl_minutes):
        """Delete preview drafts nobody decided on."""
        n = 0
        for p in self.store.pending_older_than(time.time() - ttl_minutes * 60):
            self._close(p, "expired")
            n += 1
        self.store.rate_prune()
        return n

    # ---------- chat ----------
    def chat(self, user_id, dashboard_id, message, agent):
        self.require_dashboard(user_id, dashboard_id)
        message = (message or "").strip()
        if not message:
            raise ServiceError(400, "Please type a message.")
        if len(message) > 2000:
            raise ServiceError(400, "That message is too long.")
        if self.store.rate_count("chat", user_id, 600) >= CHAT_LIMIT:  # protects the Gemini bill
            raise ServiceError(429, "You are sending messages too fast. Please wait a few minutes.")
        self.store.rate_add("chat", user_id)
        self.store.add_message(user_id, dashboard_id, "user", message)
        started = time.time()
        result = agent.handle(self, user_id, dashboard_id, message)
        self.store.add_message(user_id, dashboard_id, "assistant", result["reply"])
        p = result.get("proposal")
        self.store.save_trace(
            user_id,
            dashboard_id,
            message,
            result["reply"],
            result.get("steps"),
            "error" if result.get("error") else "proposal" if p else "answer",
            model=result.get("model"),
            proposal_id=p["id"] if p else None,
            error=result.get("error"),
            latency_ms=int((time.time() - started) * 1000),
            usage=result.get("usage"),
        )
        return {"reply": result["reply"], "proposal": public(result["proposal"]) if result.get("proposal") else None}
