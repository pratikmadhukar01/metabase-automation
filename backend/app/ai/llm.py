"""The AI model, any provider, through LiteLLM: Gemini, Claude, OpenAI, DeepSeek, OpenRouter ...

Everything is set in .env (names below); nothing about a provider is in the rest of the code:
  LLM_MODEL            the model for every chat message, as "provider/model":
                         gemini/gemini-3.5-flash-lite, anthropic/claude-haiku-5-5, openai/gpt-6-luna ...
  LLM_MODEL_STRONG     (optional) for big requests: a new dashboard, a plan, many changes at once
  LLM_FALLBACK_MODEL   (optional) used once when the chosen model is busy or out of quota
  LLM_TIMEOUT          seconds one chat message may wait for the model, retries included (default 45)
  LLM_TEMPERATURE      (default 0.2: steady answers)
  and the key of each provider used: GEMINI_API_KEY, ANTHROPIC_API_KEY, OPENAI_API_KEY, DEEPSEEK_API_KEY ...
The old names (GEMINI_MODEL, GEMINI_MODEL_STRONG, GEMINI_FALLBACK_MODEL, GEMINI_TIMEOUT) still work; a model
name without "provider/" is a Gemini model.

The rest of the app talks to a Model (start a session; first answer; answers to tool results) and gets Turns
back: text, tool calls and tokens used. This file turns that into LiteLLM's (OpenAI-shaped) messages and back.
"""

import importlib
import json
import logging
import os
import time
from typing import Any

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")  # use the price list it ships with: no download
import litellm  # noqa: E402  (after the line above, which it reads on import)

from app.core.types import JsonDict  # noqa: E402

log = logging.getLogger(__name__)

litellm.telemetry = False  # nothing is sent anywhere but to the model's own provider
litellm.drop_params = True  # a setting one provider does not take (e.g. temperature) is left out, not an error
litellm.suppress_debug_info = True

TURN_SECONDS = 45  # most time one chat message may wait for the model, retries included (LLM_TIMEOUT)
MIN_CALL_SECONDS = 10  # Gemini refuses a request deadline shorter than 10 s; others do not mind
RETRY_DELAYS = (2, 5)  # seconds to wait before each retry when the model is busy or slow

KEYS = {  # provider -> the .env name of its key (LiteLLM reads these names itself)
    "gemini": "GEMINI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "groq": "GROQ_API_KEY",
    "xai": "XAI_API_KEY",
}


# ---------------------------------------------------------------- errors: the same few kinds for every provider
class ModelUnavailable(Exception):
    """The model could not answer. user_message is safe to show; the exception text is for logs and traces."""

    kind = "unavailable"
    user_message = "The assistant is temporarily unavailable. Please try again in a moment."


class ModelBusy(ModelUnavailable):
    kind = "busy"
    user_message = "The AI is very busy right now. Please try again in a minute."


class ModelQuota(ModelUnavailable):
    kind = "quota"
    user_message = "The AI usage limit has been reached for now. Please try again later."


class ModelTimeout(ModelUnavailable):
    kind = "timeout"
    user_message = "The AI took too long to answer. Please try again."


def timeout_errors() -> tuple[type[BaseException], ...]:
    """ "Took too long" errors that may come through from the HTTP library underneath (httpx2 or httpx)."""
    found: list[type[BaseException]] = [TimeoutError, litellm.exceptions.Timeout]
    for name in ("httpx2", "httpx"):
        try:
            found.append(importlib.import_module(name).TimeoutException)
        except (ImportError, AttributeError):
            pass
    return tuple(found)


def classify(error: Exception) -> ModelUnavailable | None:
    """A provider's error as one of ours, or None if it is something else (a bug, a bad key, a bad request)."""
    text = f"{type(error).__name__}: {str(error)[:300]}"
    if isinstance(error, ModelUnavailable):
        return error
    if isinstance(error, timeout_errors()):
        return ModelTimeout(text)
    if isinstance(error, litellm.exceptions.RateLimitError):  # 429: quota or too many requests
        return ModelQuota(text)
    if isinstance(
        error,
        (
            litellm.exceptions.ServiceUnavailableError,  # 503 "high demand"
            litellm.exceptions.InternalServerError,  # 500
            litellm.exceptions.APIConnectionError,  # could not reach it
        ),
    ):
        return ModelBusy(text)
    if getattr(error, "status_code", None) in (500, 502, 503, 504, 529):  # 529: Anthropic "overloaded"
        return ModelBusy(text)
    return None


# ---------------------------------------------------------------- settings from .env
def full_name(name: str | None) -> str:
    """'provider/model' as LiteLLM wants it. A bare name is a Gemini model (the settings before LiteLLM)."""
    name = (name or "").strip()
    return name if not name or "/" in name else f"gemini/{name}"


def _env(new: str, old: str) -> str | None:
    return os.environ.get(new) or os.environ.get(old) or None


def model_setting() -> str:
    return full_name(_env("LLM_MODEL", "GEMINI_MODEL"))


def strong_setting() -> str:
    return full_name(_env("LLM_MODEL_STRONG", "GEMINI_MODEL_STRONG"))


def fallback_setting() -> str:
    return full_name(_env("LLM_FALLBACK_MODEL", "GEMINI_FALLBACK_MODEL"))


def timeout_setting() -> float:
    try:
        return float(_env("LLM_TIMEOUT", "GEMINI_TIMEOUT") or TURN_SECONDS)
    except ValueError:
        return float(TURN_SECONDS)


def temperature_setting() -> float:
    try:
        return float(os.environ.get("LLM_TEMPERATURE") or 0.2)
    except ValueError:
        return 0.2


def provider(model: str) -> str:
    return full_name(model).split("/", 1)[0]


def problem(model: str | None = None) -> str | None:
    """What is missing in .env for this model (default: LLM_MODEL), said plainly; None when it can be used."""
    model = full_name(model) if model else model_setting()
    if not model:
        return "LLM_MODEL is missing in .env (for example LLM_MODEL=gemini/gemini-3.5-flash-lite)."
    key = KEYS.get(provider(model))
    if key and not os.environ.get(key):
        return f"{key} is missing in .env (needed for {model})."
    return None


# ---------------------------------------------------------------- the model and one conversation with it
def tool_schema(declaration: JsonDict) -> JsonDict:
    """Our tool declaration (name, description, JSON-schema parameters) in the shape every provider takes."""
    params = declaration.get("parameters") or {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": declaration["name"],
            "description": declaration.get("description", ""),
            "parameters": params,
        },
    }


class LLMModel:
    """Any model LiteLLM can reach. `model` is 'provider/model'."""

    def __init__(self, model: str) -> None:
        self.model = full_name(model)
        self.turn_seconds = timeout_setting()
        self.temperature = temperature_setting()

    def start(self, system: str, history: list[tuple[str, str]], declarations: list[JsonDict]) -> "LLMSession":
        return LLMSession(self, system, history, declarations)


class LLMSession:
    """One chat message: the first answer, then answers to tool results, all before one deadline."""

    def __init__(
        self, owner: LLMModel, system: str, history: list[tuple[str, str]], declarations: list[JsonDict]
    ) -> None:
        self.owner = owner
        sys_msg: JsonDict = {"role": "system", "content": system}
        if provider(owner.model) == "anthropic":  # Claude caches only what is marked: the rules, tools and data
            sys_msg["content"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        self.messages: list[JsonDict] = [sys_msg] + [
            {"role": "assistant" if role == "model" else "user", "content": text} for role, text in history
        ]
        self.tools = [tool_schema(d) for d in declarations or []]
        self.call_ids: list[tuple[str, str]] = []  # (tool name, call id) of the last answer's tool calls
        self.deadline = time.monotonic() + owner.turn_seconds

    def _generate(self) -> Any:
        """One call, never past the deadline. Busy or slow answers are retried while time is left."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            left = self.deadline - time.monotonic()
            if left < MIN_CALL_SECONDS:  # too little time for a call: give up (the fallback model may answer)
                raise ModelTimeout(f"no time left for {self.owner.model} (attempt {attempt + 1})")
            kwargs: JsonDict = {
                "model": self.owner.model,
                "messages": self.messages,
                "temperature": self.owner.temperature,
                "timeout": left,
                "num_retries": 0,  # retried here, on our deadline
            }
            if self.tools:
                kwargs.update(tools=self.tools, tool_choice="auto")
            try:
                return litellm.completion(**kwargs)
            except Exception as e:
                err = classify(e)
                if err is None:
                    raise
                retryable = isinstance(err, (ModelBusy, ModelTimeout)) and attempt < len(RETRY_DELAYS)
                wait = RETRY_DELAYS[attempt] if retryable else 0
                if not retryable or self.deadline - time.monotonic() < wait + MIN_CALL_SECONDS:
                    raise err from e
                log.info("%s %s, retrying in %ss: %s", self.owner.model, err.kind, wait, err)
                time.sleep(wait)
        raise ModelTimeout(f"{self.owner.model}: retries used up")

    def _ask(self) -> Any:
        from app.ai.agent import Turn  # the shape the agent loop reads (imported here: agent imports this file)

        resp = self._generate()
        u = getattr(resp, "usage", None)
        details = getattr(u, "prompt_tokens_details", None)
        usage = {
            "input": getattr(u, "prompt_tokens", 0) or 0,  # includes the cached part (billed at the cached price)
            "output": getattr(u, "completion_tokens", 0) or 0,  # includes thinking tokens, billed as output
            "cached": (getattr(details, "cached_tokens", 0) or 0) or (getattr(u, "cache_read_input_tokens", 0) or 0),
        }
        choice = resp.choices[0] if getattr(resp, "choices", None) else None
        msg = getattr(choice, "message", None)
        if msg is None:
            return Turn(usage=usage)
        # the model's answer goes back exactly as it came (Gemini needs its "thought signatures" on tool calls)
        self.messages.append(msg.model_dump(exclude_none=True))
        calls, self.call_ids = [], []
        for tc in getattr(msg, "tool_calls", None) or []:
            name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or "{}")
            except (TypeError, ValueError):
                args = {"_unreadable_arguments": str(tc.function.arguments)[:300]}
            calls.append({"name": name, "args": args if isinstance(args, dict) else {}})
            self.call_ids.append((name, tc.id))
        text = (msg.content or "").strip() if isinstance(msg.content, str) else ""
        return Turn(text=text or None, calls=calls, usage=usage)

    def first(self) -> Any:
        return self._ask()

    def say(self, note: str) -> Any:
        """A note from the app (never the user's words), answered like any message."""
        self.messages.append({"role": "user", "content": note})
        return self._ask()

    def send_results(self, results: list[JsonDict]) -> Any:
        """Each tool result goes back under the id of the call it answers (in order; by name if the count differs)."""
        ids = list(self.call_ids)
        for i, r in enumerate(results):
            if len(ids) == len(results):
                call_id = ids[i][1]
            else:
                call_id = next((cid for n, cid in ids if n == r["name"]), f"call_{i}")
                ids = [x for x in ids if x[1] != call_id]
            content = json.dumps(r["response"], default=str, ensure_ascii=False)
            self.messages.append({"role": "tool", "tool_call_id": call_id, "name": r["name"], "content": content})
        return self._ask()
