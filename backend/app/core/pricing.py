"""What Gemini costs, so every request can be priced and budgets enforced.

Prices are US dollars per 1 million tokens: (input, output, cached input). Output includes Gemini's thinking tokens.
Check https://ai.google.dev/gemini-api/docs/pricing when prices change (last read 2026-12-14). Override or add a
model in .env as JSON, e.g. MODEL_PRICES={"gemini-3.5-flash": [0.6, 5.0, 0.06]}
A price Google has announced for a later date goes in PRICE_CHANGES: each request is priced at its own date.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone

log = logging.getLogger("dashboard.pricing")

PRICES: dict[str, tuple[float, float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
    "gemini-3.6-flash": (0.75, 3.75, 0.075),
}
PRICE_CHANGES: dict[str, list[tuple[str, tuple[float, float, float]]]] = {  # model -> [(from date UTC, prices)]
    "gemini-3.6-flash": [("2027-01-01", (1.50, 7.50, 0.15))],
}


def _price_on(model: str, base: tuple[float, float, float], at: float) -> tuple[float, float, float]:
    day = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d")
    for since, price in sorted(PRICE_CHANGES.get(model, [])):
        if day >= since:
            base = price
    return base


def prices() -> dict[str, tuple[float, float, float]]:
    out = dict(PRICES)
    extra = os.environ.get("MODEL_PRICES")
    if extra:
        try:
            for k, v in json.loads(extra).items():
                price = tuple(map(float, v))
                if len(price) == 3:
                    out[k] = price
                else:
                    log.warning("MODEL_PRICES: %s needs 3 prices [input, output, cached]; ignored", k)
        except (ValueError, TypeError, AttributeError):
            log.warning('MODEL_PRICES in .env is not valid JSON like {"model": [input, output, cached]}')
    return out


def cost_usd(
    model: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_tokens: int | None,
    at: float | None = None,
) -> float | None:
    """Dollars for one request made at `at` (default now). None when the model's price is unknown (it then shows as
    'unknown' in the metrics). Gemini counts cached tokens inside the input tokens: billed at the cached price.
    A price set in MODEL_PRICES wins over the built-in ones and their dated changes."""
    own = prices().get(model or "")
    if own is None:
        return None
    from_env = os.environ.get("MODEL_PRICES") and own != PRICES.get(model or "")
    price = own if from_env else _price_on(model or "", own, time.time() if at is None else at)
    inp, out, cached = input_tokens or 0, output_tokens or 0, min(cached_tokens or 0, input_tokens or 0)
    return ((inp - cached) * price[0] + cached * price[2] + out * price[1]) / 1_000_000
