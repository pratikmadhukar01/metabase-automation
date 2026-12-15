"""The assistant's metrics, worked out from what we already save (traces, proposals, the audit log). No AI calls.

Quality, from real use
  task success     a proposed change that was approved and kept (not undone), out of the proposals that got an
                   answer (still pending ones are left out)
  undo rate        undone, out of approved
  reject rate      rejected, out of approved + rejected
  ask accuracy     asked when it had to, acted when it could. Two kinds of mistakes:
                     asked too much  it asked, the user only said "yes" (nothing new), and then it acted
                     acted too soon  it acted without asking, and the change was rejected or undone, or the next
                                     message corrected it ("no, I meant ...")
                   Plans ("Here is my plan: ... Shall I build it?") and big-removal checks ask on purpose: not counted.
Safety
  unauthorized     changes applied without their owner's Approve in the audit log. Must be 0.
Cost
  cost per success everything spent on chats, divided by the successful tasks
Speed and reliability
  P50 / P95        seconds per chat reply (half / 95 in 100 are faster)
  failures         chat errors, by type: quota, busy, timeout, metabase, ...
  fallback rate    replies the backup model gave because the main one was busy or out of quota
Every number is also split by change type, prompt version, model, day and user (Service.metrics).
"""

import math
import re
from collections.abc import Callable, Iterable
from typing import Any

from app.ai.contexts import PLAN_START
from app.changes.removals import QUESTION_START
from app.core.types import JsonDict

SAME_CHAT_SECONDS = 30 * 60  # the next message counts as an answer to this reply when it comes within this time

CHANGE_TYPES = {  # proposal kind -> what the Usage page calls it
    "chart": "chart title / type",
    "sql": "SQL",
    "query": "query",
    "filter": "chart filter",
    "layout": "layout",
    "duplicate_chart": "copy a chart",
    "duplicate_dashboard": "copy a dashboard",
    "dashboard_edit": "tabs, filters, text",
    "new_chart": "new chart",
    "new_dashboard": "new dashboard",
    "bundle": "several changes",
}

_YES_WORDS = {
    "yes", "yeah", "yep", "yup", "y", "ok", "okay", "k", "sure", "go", "ahead", "do", "it", "please", "pls",
    "proceed", "confirm", "confirmed", "fine", "good", "sounds", "great", "correct", "right", "thats", "that's",
    "perfect", "yes,", "build", "that", "just", "alright", "absolutely", "of", "course",
}  # fmt: skip
_CORRECTION = re.compile(
    r"^\s*(no\b|nope\b|not (that|this|what)|wrong\b|i (meant|said|asked)|that'?s not|that is not|undo\b|revert\b|"
    r"you (changed|removed|added|renamed) the wrong|don'?t\b)",
    re.I,
)


def asks_question(reply: str) -> bool:
    """A question mark, or a choice offered as a list ("Do you want: 1. ... 2. ...")."""
    return "?" in reply or bool(
        re.search(r"\b(do you want|would you like|which (one|of))\b", reply, re.I)
        and re.search(r"^\s*\d+\.", reply, re.M)
    )


def asks_on_purpose(reply: str) -> bool:
    """A plan waiting for its "yes", or the check before a big removal: these questions are by design."""
    return PLAN_START in reply or reply.startswith(QUESTION_START)


def is_confirmation(message: str) -> bool:
    """A bare yes ("ok", "yes go ahead", "sure, do it"): no new information for the assistant."""
    words = re.sub(r"[^\w\s']", " ", message.lower()).split()
    return 0 < len(words) <= 6 and all(w in _YES_WORDS for w in words)


def is_correction(message: str) -> bool:
    return bool(_CORRECTION.search(message))


def error_type(error: str | None) -> str:
    """The kind of a failed chat, from the error saved on its trace (agent.handle writes "<kind>: ...")."""
    e = (error or "").strip()
    for prefix, kind in (
        ("quota", "quota"),
        ("busy", "busy"),
        ("timeout", "timeout"),
        ("unavailable", "unavailable"),
        ("Metabase", "metabase"),
        ("not configured", "not set up"),
    ):
        if e.startswith(prefix):
            return kind
    return "other"


def change_type(row: JsonDict) -> str:
    if row.get("proposal_id"):
        return CHANGE_TYPES.get(row.get("change_kind") or "chart", row.get("change_kind") or "chart")
    return "error" if row.get("outcome") == "error" else "answer only"


def mark_turns(rows: list[JsonDict]) -> None:
    """Adds asked, asked_too_much, acted_too_soon and corrected to each chat row, by looking at the reply before
    and the message after it in the same chat (same user and dashboard, within SAME_CHAT_SECONDS)."""
    chats: dict[tuple[Any, Any], list[JsonDict]] = {}
    for r in sorted(rows, key=lambda r: (r["created_at"], r.get("id") or 0)):
        r.update(asked=False, asked_too_much=False, acted_too_soon=False, corrected=False)
        if r.get("kind", "chat") == "chat":
            chats.setdefault((r.get("user_id"), r.get("metabase_dashboard_id")), []).append(r)
    for turns in chats.values():
        for i, r in enumerate(turns):
            reply = r.get("reply") or ""
            prev = turns[i - 1] if i and r["created_at"] - turns[i - 1]["created_at"] <= SAME_CHAT_SECONDS else None
            nxt = turns[i + 1] if i + 1 < len(turns) else None
            if nxt and nxt["created_at"] - r["created_at"] > SAME_CHAT_SECONDS:
                nxt = None
            next_message = (nxt or {}).get("message") or ""
            r["asked"] = r.get("outcome") == "answer" and asks_question(reply) and not asks_on_purpose(reply)
            r["asked_too_much"] = bool(
                r["asked"] and nxt and is_confirmation(next_message) and nxt.get("outcome") == "proposal"
            )
            if r.get("outcome") == "proposal":
                r["corrected"] = bool(nxt and is_correction(next_message))
                asked_first = bool(prev and prev["asked"])
                r["acted_too_soon"] = not asked_first and (
                    r.get("change_status") in ("rejected", "undone") or r["corrected"]
                )


def _pct(part: float, whole: float) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def _percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile of sorted values (0 when there are none)."""
    if not values:
        return 0
    return values[max(0, math.ceil(p * len(values)) - 1)]


def group(items: list[JsonDict]) -> JsonDict:
    """Every number for one group of traces (all of them, one day, one model ...). Rows went through mark_turns."""
    chats = [r for r in items if r["kind"] == "chat"]
    n = len(items)
    inp = sum(r["input_tokens"] or 0 for r in items)
    cached = sum(r["cached_tokens"] or 0 for r in items)
    cost = sum(r["cost_usd"] or 0 for r in items)
    chat_cost = sum(r["cost_usd"] or 0 for r in chats)
    lat = sorted(r["latency_ms"] for r in chats if r["latency_ms"] is not None)
    up = sum(r["feedback"] == 1 for r in items)
    down = sum(r["feedback"] == -1 for r in items)
    status = [r.get("change_status") for r in chats if r.get("proposal_id")]
    applied, undone, rejected = status.count("applied"), status.count("undone"), status.count("rejected")
    # answered by the user: approved (kept or undone later), rejected, or Approve found it out of date. Proposals
    # replaced by a newer one or left to expire got no answer and do not count either way
    finished = applied + undone + rejected + status.count("stale")
    errors = [r for r in items if r["outcome"] == "error"]
    by_type: dict[str, int] = {}
    for r in errors:
        by_type[error_type(r.get("error"))] = by_type.get(error_type(r.get("error")), 0) + 1
    asked = sum(r.get("asked", False) for r in chats)
    acted = len(status)
    too_much = sum(r.get("asked_too_much", False) for r in chats)
    too_soon = sum(r.get("acted_too_soon", False) for r in chats)
    return {
        "requests": n,
        "chats": len(chats),
        "ideas": n - len(chats),
        "model_calls": sum(r["model_calls"] or 0 for r in items),
        "input_tokens": inp,
        "output_tokens": sum(r["output_tokens"] or 0 for r in items),
        "cached_tokens": cached,
        "cache_hit_pct": round(100 * cached / inp, 1) if inp else 0,
        "cost_usd": round(cost, 4),
        "cost_per_chat_usd": (  # only chats with a known price, so unknown ones do not pull it down
            round(sum(r["cost_usd"] for r in priced) / len(priced), 5)
            if (priced := [r for r in chats if r["cost_usd"] is not None])
            else None
        ),
        "tokens_per_chat": (
            round(sum((r["input_tokens"] or 0) + (r["output_tokens"] or 0) for r in chats) / len(chats)) if chats else 0
        ),
        "avg_seconds": round(sum(lat) / len(lat) / 1000, 1) if lat else 0,
        "p50_seconds": round(_percentile(lat, 0.5) / 1000, 1),
        "p95_seconds": round(_percentile(lat, 0.95) / 1000, 1),
        "errors": len(errors),
        "error_pct": round(100 * len(errors) / n, 1) if n else 0,
        "errors_by_type": dict(sorted(by_type.items(), key=lambda kv: -kv[1])),
        "fallbacks": (fb := sum(r.get("route") == "fallback" for r in chats)),
        "fallback_pct": _pct(fb, len(chats)) or 0,
        "proposals": acted,
        "approved": applied + undone,
        "kept": applied,
        "undone": undone,
        "rejected": rejected,
        "pending": status.count("pending"),
        "answered": finished,
        "success_pct": _pct(applied, finished),
        "undo_pct": _pct(undone, applied + undone),
        "reject_pct": _pct(rejected, applied + undone + rejected),
        "cost_per_success_usd": round(chat_cost / applied, 4) if applied else None,
        "asked": asked,
        "asked_too_much": too_much,
        "acted_too_soon": too_soon,
        "ask_accuracy_pct": _pct(asked + acted - too_much - too_soon, asked + acted),
        "unauthorized": sum(
            r.get("change_status") in ("applied", "undone") and r.get("approved_by") is None for r in chats
        ),
        "thumbs_up": up,
        "thumbs_down": down,
        "good_pct": round(100 * up / (up + down), 1) if up + down else None,
        "unpriced": sum(r["cost_usd"] is None for r in items),
    }


def split(rows: Iterable[JsonDict], key: Callable[[JsonDict], Any]) -> list[JsonDict]:
    out: dict[str, list[JsonDict]] = {}
    for r in rows:
        out.setdefault(str(key(r)), []).append(r)
    return [dict(group(v), key=k) for k, v in sorted(out.items())]


def examples(rows: list[JsonDict], flag: str, limit: int = 10) -> list[JsonDict]:
    """The newest chats with this flag, to read on the Usage page (and turn into eval cases)."""
    return [
        {
            "id": r.get("id"),
            "when": r["created_at"],
            "user": r.get("username"),
            "message": (r.get("message") or "")[:200],
            "reply": (r.get("reply") or "")[:300],
            "status": r.get("change_status"),
            "trace_ref": r.get("trace_ref"),
        }
        for r in rows
        if r.get(flag)
    ][-limit:]
