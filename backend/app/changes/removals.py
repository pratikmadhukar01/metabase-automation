"""Big removals ask "are you sure?" first, in code, whatever Gemini does.

A removal takes charts off a dashboard (the charts themselves are kept, and Undo puts them back). Taking off many
charts at once, or every chart, is easy to approve by mistake, so the app asks the analyst in the chat before it even
builds the preview. Only a "yes" to that question (Gemini proposing the same removals again in the next message)
lets the preview be built. The preview then also shows a warning listing what goes.
"""

import time

from app.core.types import JsonDict

BIG = 3  # removing this many charts (or every chart on the dashboard) needs a "yes" first
CONFIRM_SECONDS = 15 * 60  # a "yes" counts only this long after the question
QUESTION_START = "Please confirm before I prepare this:"


def removed_charts(items: list[JsonDict]) -> dict[int, str]:
    """{chart id: name} of every chart these changes take off the dashboard."""
    return {
        int(i["chart_id"]): i.get("chart_name") or f"Chart {i['chart_id']}"
        for i in items
        if i.get("kind") == "layout" and i.get("layout_action") == "remove" and i.get("chart_id")
    }


def chart_ids_on(dash: JsonDict) -> set[int]:
    return {int(dc["card_id"]) for dc in dash.get("dashcards") or [] if dc.get("card_id")}


def is_big(removed: dict[int, str], on_dashboard: set[int]) -> bool:
    return len(removed) >= BIG or (bool(removed) and on_dashboard <= set(removed))


def _names(removed: dict[int, str]) -> str:
    names = [f'"{n}"' for n in removed.values()]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def question(removed: dict[int, str], on_dashboard: set[int]) -> str:
    n = len(removed)
    what = "1 chart" if n == 1 else f"{n} charts"
    empty = " That leaves the dashboard with no charts." if on_dashboard <= set(removed) else ""
    return (
        f"{QUESTION_START} this takes {what} off the dashboard: {_names(removed)}.{empty} "
        "Anyone using it will no longer see these insights. The charts themselves are kept, and Undo can put them "
        "back. Should I go ahead? (yes / no)"
    )


def warning(removed: dict[int, str]) -> str:
    n = len(removed)
    return (
        f"Removes {'1 chart' if n == 1 else f'{n} charts'} from this dashboard: {_names(removed)}. "
        "The charts are kept; Undo puts them back."
    )


def answers(reply: JsonDict, removed: dict[int, str]) -> bool:
    """Is this (the assistant's last chat message) our question about these charts, recent enough?
    Every chart now removed must be named in it, so a "yes" cannot be stretched to more charts."""
    text = reply.get("content") or ""
    return (
        text.startswith(QUESTION_START)
        and time.time() - (reply.get("created_at") or 0) <= CONFIRM_SECONDS
        and all(f'"{name}"' in text for name in removed.values())
    )
