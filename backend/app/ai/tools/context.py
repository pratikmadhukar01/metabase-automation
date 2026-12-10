"""Per-request state for the tools: who the user is and which dashboards and charts they own."""

from app.integrations import metabase as m


class Context:
    """Per-request state: who the user is, which dashboards they own, proposals made so far."""

    def __init__(self, user_id, dashboard_ids):
        self.user_id = user_id
        self.dashboard_ids = set(dashboard_ids)
        self.proposals = {}
        self._charts = {}  # dashboard_id -> {chart_id: summary}, cached for the request
        self._dash = {}

    def dashboard(self, dashboard_id):
        if dashboard_id not in self._dash:
            self._dash[dashboard_id] = m.get_dashboard(dashboard_id)
        return self._dash[dashboard_id]

    def charts_on(self, dashboard_id):
        if dashboard_id not in self._charts:
            dash = self.dashboard(dashboard_id)
            found = {}
            for dc in dash.get("dashcards", []):
                card = dc.get("card") or {}
                if card.get("id"):  # skip text/heading boxes
                    found[card["id"]] = summary(card)
            self._charts[dashboard_id] = found
        return self._charts[dashboard_id]

    def dashboard_of(self, chart_id):
        for d in sorted(self.dashboard_ids):
            if chart_id in self.charts_on(d):
                return d
        return None

    def owns_chart(self, chart_id):
        return self.dashboard_of(chart_id) is not None


def summary(card):
    return {
        "id": card["id"],
        "name": card.get("name"),
        "display": card.get("display"),
        "description": card.get("description"),
    }
