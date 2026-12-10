"""Per-request state for the tools: who the user is and which dashboards and charts they own."""

from collections.abc import Iterable

from app.core.types import JsonDict, Proposal
from app.integrations import metabase as m


class Context:
    """Per-request state: who the user is, which dashboards they own, proposals made so far."""

    def __init__(self, user_id: int, dashboard_ids: Iterable[int]) -> None:
        self.user_id = user_id
        self.dashboard_ids = set(dashboard_ids)
        self.proposals: dict[str, Proposal] = {}
        self._charts: dict[int, dict[int, JsonDict]] = {}  # dashboard_id -> {chart_id: summary}, cached for the request
        self._dash: dict[int, JsonDict] = {}

    def dashboard(self, dashboard_id: int) -> JsonDict:
        if dashboard_id not in self._dash:
            self._dash[dashboard_id] = m.get_dashboard(dashboard_id)
        return self._dash[dashboard_id]

    def charts_on(self, dashboard_id: int) -> dict[int, JsonDict]:
        if dashboard_id not in self._charts:
            dash = self.dashboard(dashboard_id)
            found = {}
            for dc in dash.get("dashcards", []):
                card = dc.get("card") or {}
                if card.get("id"):  # skip text/heading boxes
                    found[card["id"]] = summary(card)
            self._charts[dashboard_id] = found
        return self._charts[dashboard_id]

    def dashboard_of(self, chart_id: int) -> int | None:
        for d in sorted(self.dashboard_ids):
            if chart_id in self.charts_on(d):
                return d
        return None

    def owns_chart(self, chart_id: int) -> bool:
        return self.dashboard_of(chart_id) is not None


def summary(card: JsonDict) -> JsonDict:
    return {
        "id": card["id"],
        "name": card.get("name"),
        "display": card.get("display"),
        "description": card.get("description"),
    }
