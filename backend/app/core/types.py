"""Names for the kinds of data passed around, so function signatures say what they take and give.

They are plain dicts underneath (JSON from Metabase, rows from our database); the names are for readers
and for the type checker (mypy).
"""

from collections.abc import Callable
from typing import Any

JsonDict = dict[str, Any]
"""A JSON object: a Metabase chart or dashboard, a tool's arguments, an API response, ..."""

Proposal = dict[str, Any]
"""A change waiting for (or past) the user's decision: id, user_id, dashboard_id, chart_id, kind, field,
old, new, status ("pending", "applied", ...), draft_id and feature-specific fields (see app/db/store.py)."""

ToolResult = dict[str, Any]
"""What a Gemini tool returns: the data asked for, or {"error": "why not"}."""

BackupFn = Callable[[str, JsonDict], int]
"""Saves a backup (name, state) before a change and returns the backup's id."""
