"""Who may see and change which dashboard. Metabase decides: nothing is assigned in this app.

MetabaseAccess (the app): every answer is asked fresh from Metabase with the user's own session, so groups and
collection permissions set in Metabase apply at once (added to a group: the dashboards appear; removed: the next
request is refused).
GrantsAccess: fixed answers for tests, evals and offline tools, which have no real Metabase users.
"""

from typing import Protocol

from app.core.types import JsonDict
from app.integrations import metabase as m


class Access(Protocol):
    def dashboards(self, user_id: int) -> list[JsonDict]:
        """[{id, name, can_write}] the user may open."""
        ...

    def level(self, user_id: int, dashboard_id: int) -> str | None:
        """'write', 'read' or None."""
        ...

    def can_read_card(self, user_id: int, card_id: int) -> bool: ...

    def home_collection(self, user_id: int) -> int | None:
        """Where a new dashboard goes when the user may not add to the one they are on: their own collection."""
        ...

    def created(self, user_id: int, dashboard_id: int, name: str) -> None:
        """A dashboard this user just made (by approving a new or copied dashboard)."""
        ...


class NotSignedIn(Exception):
    """No Metabase session for this user in this request."""


class MetabaseAccess:
    def _check(self, user_id: int) -> None:
        if m.session_owner() != user_id:  # the session in use belongs to someone else, or there is none
            raise NotSignedIn()

    def dashboards(self, user_id: int) -> list[JsonDict]:
        self._check(user_id)
        return m.visible_dashboards()

    def level(self, user_id: int, dashboard_id: int) -> str | None:
        self._check(user_id)
        return m.access(dashboard_id)

    def can_read_card(self, user_id: int, card_id: int) -> bool:
        self._check(user_id)
        return m.can_read_card(card_id)

    def home_collection(self, user_id: int) -> int | None:
        self._check(user_id)
        found = m.current_user().get("personal_collection_id")
        return int(found) if found is not None else None

    def created(self, user_id: int, dashboard_id: int, name: str) -> None:
        return None  # Metabase already lets them in: it is in a collection they may add to


class GrantsAccess:
    """{user_id: {dashboard_id: 'write' | 'read'}}; a dashboard a user makes is theirs to change."""

    def __init__(self) -> None:
        self.grants: dict[int, dict[int, str]] = {}
        self.names: dict[int, str] = {}

    def grant(self, user_id: int, dashboard_id: int, name: str = "", level: str = "write") -> None:
        self.grants.setdefault(user_id, {})[dashboard_id] = level
        self.names[dashboard_id] = name or self.names.get(dashboard_id) or f"Dashboard {dashboard_id}"

    def revoke(self, user_id: int, dashboard_id: int) -> None:
        self.grants.get(user_id, {}).pop(dashboard_id, None)

    def dashboards(self, user_id: int) -> list[JsonDict]:
        """Like Metabase: a dashboard deleted since is not listed."""
        mine = [(d, lvl) for d, lvl in self.grants.get(user_id, {}).items() if self._exists(d)]
        return sorted(
            ({"id": d, "name": self.names[d], "can_write": lvl == "write"} for d, lvl in mine),
            key=lambda d: str(d["name"]),
        )

    @staticmethod
    def _exists(dashboard_id: int) -> bool:
        try:
            return not m.get_dashboard(dashboard_id).get("archived")
        except m.MetabaseError:
            return False

    def level(self, user_id: int, dashboard_id: int) -> str | None:
        return self.grants.get(user_id, {}).get(dashboard_id)

    def can_read_card(self, user_id: int, card_id: int) -> bool:
        for d in self.grants.get(user_id, {}):
            try:
                cards = {dc.get("card_id") for dc in m.get_dashboard(d).get("dashcards", [])}
            except m.MetabaseError:
                continue
            if card_id in cards:
                return True
        return False

    def home_collection(self, user_id: int) -> int | None:
        return 9000 + user_id  # a pretend personal collection

    def created(self, user_id: int, dashboard_id: int, name: str) -> None:
        self.grant(user_id, dashboard_id, name)
