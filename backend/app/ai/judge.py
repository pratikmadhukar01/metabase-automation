"""Short questions of meaning, answered by the AI instead of word lists in code ("does this chart show what the user
listed?", "is the user asking about money?", "which columns hold the delivery date?"). One small model call with a
JSON answer; the code that asks checks the answer against the real data and never trusts it further than that.
No judge (outside a chat, in tests) or no answer: the caller's check is skipped, never guessed."""

import json
import logging
import re
from typing import Any, Callable

from app.core.types import JsonDict

log = logging.getLogger(__name__)

SYSTEM = (
    "You answer one question about a business user's request to a dashboard assistant, or about the data the "
    "assistant found. Judge by meaning in any wording, language or spelling, never by matching words. Reply with "
    "one JSON object only, in exactly the shape asked, with no other text."
)

Judge = Callable[[str], JsonDict | None]


def _json(text: str | None) -> JsonDict | None:
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        out = json.loads(body[start : end + 1])
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def make(model: Any, spent: Callable[[JsonDict], None] | None = None, steps: list[JsonDict] | None = None) -> Judge:
    """A judge on this model. `spent` gets each call's usage (it is counted in the turn's cost); `steps` gets each
    question and answer (the turn's trace shows what was judged)."""

    def judge(question: str) -> JsonDict | None:
        try:
            turn = model.start(SYSTEM, [("user", question)], []).first()
        except Exception as e:  # a busy or failing model never breaks the turn: the check is skipped
            log.info("judge skipped: %s", e)
            if steps is not None:
                steps.append({"tool": "judge", "args": {"question": question[:500]}, "error": f"skipped: {e}"[:200]})
            return None
        if spent is not None:
            spent(turn.usage or {})
        answer = _json(turn.text)
        if steps is not None:
            steps.append({"tool": "judge", "args": {"question": question[:500]}, "answer": answer,
                          "error": None if answer is not None else f"unreadable: {(turn.text or '')[:150]}"})  # fmt: skip
        return answer

    return judge


def ask(ctx: Any, question: str) -> JsonDict | None:
    """The answer, or None with no judge here or no usable answer."""
    judge = getattr(ctx, "judge", None)
    return judge(question) if judge is not None else None
