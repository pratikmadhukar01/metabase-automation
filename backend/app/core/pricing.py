"""What Gemini costs, so every request can be priced and budgets enforced.

Prices are US dollars per 1 million tokens: (input, output, cached input). Output includes Gemini's thinking tokens.
Check https://ai.google.dev/pricing when prices change. Override or add a model in .env as JSON, e.g.
MODEL_PRICES={"gemini-3.5-flash": [0.6, 5.0, 0.06]}
"""

import json
import logging
import os

log = logging.getLogger("dashboard.pricing")

PRICES: dict[str, tuple[float, float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
}


def prices() -> dict[str, tuple[float, float, float]]:
    out = dict(PRICES)
    extra = os.environ.get("MODEL_PRICES")
    if extra:
        try:
            out.update({k: tuple(map(float, v)) for k, v in json.loads(extra).items()})
        except (ValueError, TypeError, AttributeError):
            log.warning('MODEL_PRICES in .env is not valid JSON like {"model": [input, output, cached]}')
    return out


def cost_usd(
    model: str | None, input_tokens: int | None, output_tokens: int | None, cached_tokens: int | None
) -> float | None:
    """Dollars for one request. None when the model's price is unknown (it then shows as 'unknown' in the metrics).
    Gemini counts cached tokens inside the input tokens: they are billed at the cheaper cached price."""
    price = prices().get(model or "")
    if price is None:
        return None
    inp, out, cached = input_tokens or 0, output_tokens or 0, min(cached_tokens or 0, input_tokens or 0)
    return ((inp - cached) * price[0] + cached * price[2] + out * price[1]) / 1_000_000
