"""What the assistant's own reply says, read by the AI once per reply (FEAT-8 stage B step 4), instead of word lists
("I can't see ..." in other words slipped past them).

The app checks a reply in words before the user sees it: does it claim a change nobody made, name a figure nobody
read, say data is missing without a look? Lists come back as the reply's own sentences, so code can check they are
really there and take out exactly those. With no answer (no AI here, busy, unreadable) the older check decides."""

import re
from typing import Any, Callable

from app.ai import judge
from app.core.types import JsonDict

SENTENCES: dict[str, str] = {
    "claims_change": "say that a preview or change was made or is ready now, or tell the user to look at, approve or "
    "reject one (not a question, an offer, a plan, what is already on the dashboard, or what happened earlier)",
    "names_result": "state a figure or a winner from the data as a fact (an amount, a count, a share, which one is "
    "highest or lowest ...), not what a chart shows or could show",
    "cannot_look": "say the assistant cannot see, read or look up the numbers",
}
FACTS: dict[str, str] = {
    "says_no_data": "it says some data, field or information is not in the tables or not recorded (not: missing "
    "access rights, not being able to see the numbers, or what a chart cannot do)",
    "offers_instead": "it asks whether to build or make what the user just asked for, or gives a plan to say yes to",
    "cites_rejection": "it turns the request down because the user rejected or did not want it earlier",
    "offers_sql": "it asks whether to make something with SQL",
    "jargon": "it uses technical words a business reader does not know (SQL, query builder, joins, schema, code names "
    "of tables or columns such as order_id); names in quotes do not count",
    "yes_then_no": "it opens by saying yes and then says that same thing cannot be done",
    "refuses": "it says that something the user asked for cannot be done",
}


def question(message: str, reply: str) -> str:
    lists = "\n".join(f"- {k}: the sentences that {v}" for k, v in SENTENCES.items())
    facts = "\n".join(f"- {k}: {v}" for k, v in FACTS.items())
    shape = ", ".join([f'"{k}": [..]' for k in SENTENCES] + [f'"{k}": true|false' for k in FACTS])
    return (
        f'The user wrote: "{message}"\nThe assistant is about to answer:\n"""\n{reply[:3000]}\n"""\n'
        "No change or preview was made in this turn. Read the answer by meaning, in any wording or language.\n"
        f"Lists of its sentences, copied exactly ([] when none):\n{lists}\nTrue or false:\n{facts}\nAnswer {{{shape}}}."
    )


def _plain(text: Any) -> str:
    return re.sub(r"[\W_]+", " ", str(text or "")).strip().lower()


def sentences(text: str) -> list[str]:
    return [x for x in re.split(r"(?<=[.!?])\s+|\n+", (text or "").strip()) if x.strip()]


class Read:
    """The AI's reading of one reply, asked when first needed."""

    def __init__(self, ctx: Any, message: str, text: str) -> None:
        self._ctx, self._message, self._text = ctx, message, text or ""
        self._answer: JsonDict | None = None
        self._asked = False

    def _get(self, key: str) -> Any:
        if not self._asked:
            self._asked = True
            scripted = getattr(self._ctx, "reply_reads", None)
            if scripted is not None:  # tests and eval replays give the reading themselves
                self._answer = scripted.pop(0) if scripted else None
            elif self._text.strip() and getattr(self._ctx, "reads_replies", False):
                self._answer = judge.ask(self._ctx, question(self._message, self._text))
        return (self._answer or {}).get(key)

    def says(self, key: str, fallback: Callable[[], bool]) -> bool:
        got = self._get(key)
        return got if isinstance(got, bool) else fallback()

    def lines(self, key: str) -> list[str] | None:
        """The reply's sentences of this kind; None when there is no usable reading. A sentence that is not in the
        reply is not trusted."""
        got = self._get(key)
        if not isinstance(got, list):
            return None
        whole = _plain(self._text)
        real = [str(x) for x in got if _plain(x) and _plain(x) in whole]
        return real if real or not got else None

    def has(self, key: str, fallback: Callable[[], bool]) -> bool:
        got = self.lines(key)
        return fallback() if got is None else bool(got)

    def is_one(self, sentence: str, key: str, fallback: Callable[[], bool]) -> bool:
        """This sentence of the reply is one of that kind."""
        got = self.lines(key)
        if got is None:
            return fallback()
        mine = _plain(sentence)
        return bool(mine) and any(mine in _plain(x) or _plain(x) in mine for x in got)
