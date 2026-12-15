"""What each AI model costs, so every request can be priced and budgets enforced (any provider).

Prices are US dollars per 1 million tokens: (input, output, cached input). Output includes thinking tokens.
Read from the providers' own pricing pages on 2026-12-15: aistudio.google.com/docs/pricing,
platform.claude.com/docs/en/about-claude/pricing, developers.openai.com/api/docs/pricing. Check them when prices
change. A model is looked up by its name without "provider/" (gemini/gemini-3.5-flash-lite -> gemini-3.5-flash-lite).
Override or add a model in .env as JSON, e.g. MODEL_PRICES={"gemini-3.5-flash": [0.6, 5.0, 0.06]}. A model in
neither place is priced from LiteLLM's own price list when it has one, else shown as unknown.
A price a provider has announced for a later date goes in PRICE_CHANGES: each request is priced at its own date.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone

log = logging.getLogger("dashboard.pricing")

PRICES: dict[str, tuple[float, float, float]] = {
    # Google Gemini
    "gemini-3.1-flash-lite": (0.25, 1.50, 0.025),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
    "gemini-3.6-flash": (0.75, 3.75, 0.075),
    "gemini-3.8-flash": (0.75, 3.75, 0.075),
    "gemini-4-hydrogen": (1.50, 7.50, 0.075),
    "gemini-3.1-pro-preview": (2.00, 12.00, 0.20),
    "gemini-4-neon": (3.00, 15.00, 0.15),
    "gemini-4-carbon": (4.00, 20.00, 0.20),
    # Anthropic Claude (Haiku 5.5: prompts up to 100k tokens, ours are far below)
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    # OpenAI
    "gpt-6-luna": (0.10, 0.50, 0.01),
    "gpt-5.4-nano": (0.20, 1.25, 0.02),
    "gpt-5.4-mini": (0.75, 4.50, 0.075),
    "gpt-6.1-terra": (1.00, 5.00, 0.05),
    "gpt-6.2-sol": (2.00, 10.00, 0.10),
    "gpt-6.3-astra": (8.00, 40.00, 0.40),
}
PRICE_CHANGES: dict[str, list[tuple[str, tuple[float, float, float]]]] = {  # model -> [(from date UTC, prices)]
    "gemini-3.6-flash": [("2027-01-01", (1.50, 7.50, 0.15))],
    "gemini-3.8-flash": [("2027-01-01", (1.50, 7.50, 0.15))],
}


def bare(model: str | None) -> str:
    """The model's name without its provider: 'anthropic/claude-haiku-5-5' -> 'claude-haiku-5-5'."""
    return (model or "").split("/", 1)[-1]


def _litellm_price(model: str) -> tuple[float, float, float] | None:
    """LiteLLM's own price list (shipped with it), for a model we have no price for."""
    try:
        import litellm

        info = litellm.model_cost.get(model) or litellm.model_cost.get(bare(model))
    except Exception:  # LiteLLM missing or its list unreadable: unknown, as before
        return None
    if not info or info.get("input_cost_per_token") is None or info.get("output_cost_per_token") is None:
        return None
    inp, out = float(info["input_cost_per_token"]) * 1e6, float(info["output_cost_per_token"]) * 1e6
    cached = info.get("cache_read_input_token_cost")
    return inp, out, float(cached) * 1e6 if cached is not None else inp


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
    'unknown' in the metrics). Cached tokens are counted inside the input tokens (LiteLLM gives every provider's
    that way): they are billed at the cached price.
    A price set in MODEL_PRICES wins over the built-in ones and their dated changes."""
    table = prices()
    name = model if model in table else bare(model)
    own = table.get(name) or _litellm_price(model or "")
    if own is None:
        return None
    from_env = os.environ.get("MODEL_PRICES") and own != PRICES.get(name)
    price = own if from_env or name not in table else _price_on(name, own, time.time() if at is None else at)
    inp, out, cached = input_tokens or 0, output_tokens or 0, min(cached_tokens or 0, input_tokens or 0)
    return ((inp - cached) * price[0] + cached * price[2] + out * price[1]) / 1_000_000
