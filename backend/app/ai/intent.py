"""What the user's message asks for, read by the AI once per message (FEAT-8 stage B), instead of keyword rules
("add charts: revenue by weekday ..." was offered, not built: the rule only knew "add a chart").

It runs beside the first model call, so it rarely adds to the wait. Each guard asks `wants(key)`; with no answer
(no AI here, a slow or unreadable answer) the guard's own older check decides, never a guess."""

import logging
import threading
from typing import Any, Callable

from app.core.types import JsonDict

log = logging.getLogger(__name__)

# what each answer means, for the AI; the keys are what the guards ask
QUESTIONS: dict[str, str] = {
    "build": "they ask to add or build one or more particular new charts now (named by what each shows), not for "
    "ideas and not for a whole new dashboard",
    "ideas": "they only ask for ideas or suggestions of charts and ask for no change yet",
    "change": "they ask for any change to the dashboard (a chart, filter, tab, layout, colour, title ...), a yes to "
    "an offered change included",
    "data_question": "they ask about figures or facts in the data (how much, how many, which is most ...) and ask "
    "for no change to the dashboard",
    "why": "they ask why, or complain about, what the assistant did, and ask for no new change",
    "redo": "they ask for the same change as last time again",
    "type_only": "they ask only to change the chart type (bar, line, pie ...) of a chart already on the dashboard, "
    "and nothing else",
    "undo": "they ask to undo, revert or put back an earlier change (saying it picked the wrong one is not undo)",
    "agrees": "they say yes to (or ask to go ahead with, add or build) what the assistant last offered or asked, "
    "naming nothing new themselves (a thank-you or 'ok' that only closes the talk is not a yes)",
    "other_one": 'they say the assistant picked the wrong thing ("the other one", "wrong one") without saying which '
    "one they mean",
    "new_dashboard": "they ask for a whole new, separate dashboard (not a tab on this one)",
    "empty_dashboard": "they ask for a new dashboard with no charts in it",
    "copy_dashboard": "they ask to copy or duplicate this dashboard",
    "moves_charts": "they ask to move or group charts already on the dashboard (into a tab or another place)",
    "one_chart_moved": "they ask to move exactly one chart",
    "close_gap": "they ask to close a gap or empty space on the dashboard",
    "arrange_all": "they ask to rearrange every chart (the whole dashboard, all rows), not one row or chart",
    "another_copy": "they ask for a chart like one already on the dashboard again (a second one, a copy, another "
    "version)",
    "unnamed_chart": "they point to a chart only as 'it', 'this', 'that chart' ..., and nothing in the message says "
    "which chart (not when they mean every chart)",
    "stacked_bars": "they want a chart's bars stacked on top of each other (not charts placed under each other)",
    "data_change": "they ask to delete, add or change the stored data itself (rows, records, tables), not what the "
    "dashboard shows",
    "technical": "they use technical database words themselves (SQL, query builder, joins, code names of columns)",
}
# asked in the same read: a number, or null
NUMBERS: dict[str, str] = {
    "count": "how many charts they ask for (null when they name no number)",
}
WAIT_SECONDS = 20.0  # the guards wait this long at most; then their older check decides


def question(message: str, last_reply: str) -> str:
    keys = ", ".join([f'"{k}": true|false' for k in QUESTIONS] + [f'"{k}": <number>|null' for k in NUMBERS])
    meaning = "\n".join(f"- {k}: {v}" for k, v in {**QUESTIONS, **NUMBERS}.items())
    return (
        f'The assistant last said: "{(last_reply or "")[:600]}"\nThe user now writes: "{message}"\n'
        f"What does the user's message ask for? Read it by meaning, in any wording or language:\n{meaning}\n"
        f"Answer {{{keys}}}."
    )


class Intent:
    """The AI's reading of one message, asked in the background. `wants(key)`: True/False, or None when unknown."""

    def __init__(self, ask: Callable[[], JsonDict | None] | None = None, answer: JsonDict | None = None) -> None:
        self._answer = answer
        self._done = threading.Event()
        if ask is None:
            self._done.set()
            return

        def run() -> None:
            try:
                self._answer = ask()
            except Exception as e:  # never breaks the turn: the guards fall back to their own checks
                log.info("intent not read: %s", e)
            finally:
                self._done.set()

        threading.Thread(target=run, daemon=True, name="intent").start()

    def wants(self, key: str) -> bool | None:
        if not self._done.wait(WAIT_SECONDS):
            return None
        got = (self._answer or {}).get(key)
        return got if isinstance(got, bool) else None

    def number(self, key: str) -> int | None:
        """The number read (0: they named none), or None when unknown."""
        if not self._done.wait(WAIT_SECONDS) or key not in (self._answer or {}):
            return None
        got = (self._answer or {})[key]
        return got if isinstance(got, int) and not isinstance(got, bool) else 0


def read(judge: Callable[[str], JsonDict | None] | None, message: str, last_reply: str) -> Intent:
    """Starts reading the message with the judge (none: an Intent that knows nothing)."""
    if judge is None:
        return Intent()
    return Intent(lambda: judge(question(message, last_reply)))


def wants(ctx: Any, key: str, fallback: Callable[[], bool]) -> bool:
    """The AI's reading when there is one, else the older check."""
    got = ctx.intent.wants(key) if getattr(ctx, "intent", None) is not None else None
    return fallback() if got is None else got
