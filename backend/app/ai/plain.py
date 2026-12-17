"""Tool errors are written for the AI ("Say so plainly; ... propose_query still work"). Where one reaches a person
directly (developer tools, the "could not prepare" reply), only its sentences about the dashboard are shown (BUG-44)."""

import re

FOR_THE_MODEL = re.compile(
    r"\b(propose_\w+|get_\w+|list_\w+|run_\w+|tell the user|the user (did|does|has|wants|asked|said|may)|say so|"
    r"do not|ask them|ask the user|use exactly|"
    r"instead:|reply|offer|chart_ids?|chart_id|dashboard_id|new_value|together_with|is_new_chart|app_note)\b|\(add \"",
    re.I,
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"(])")
# a sentence that tells the AI what to do next ("Ask which slice ...", "Check each argument's type and try again")
_TO_THE_MODEL = re.compile(r"^\s*(ask|offer|tell|say|call|check each|pick|choose|retry)\b|\b(argument|try again)\b", re.I)


def for_user(text: str, fallback: str = "That cannot be done here.") -> str:
    """The sentences of a tool error a person should read: those with no tool names or instructions to the AI."""
    kept = [s for s in _SENTENCE.split(str(text or "").strip())
            if s and not FOR_THE_MODEL.search(s) and not _TO_THE_MODEL.search(s)]  # fmt: skip
    out = " ".join(kept).strip()
    return out or fallback
