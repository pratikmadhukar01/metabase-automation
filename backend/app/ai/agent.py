"""The chat brain: Gemini decides which tool to use, our backend runs it.

Flow per user message:
  1. Build the context (contexts.py, versioned): rules, dashboard data, recent chat, the tool list.
  2. Ask Gemini. If it asks for tools, run them (read-only), send the results back, repeat.
  3. If it asks for propose_change, our service validates it, builds the Before/After draft and the loop ends.
  4. Otherwise Gemini's text (an answer or a clarifying question) goes to the user.

Gemini never writes to Metabase and can only reach the dashboard the user has open.
All Gemini-specific code is in GeminiModel, so the loop can be tested with a fake model.
"""

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.ai import contexts, tools
from app.core.types import JsonDict
from app.integrations import metabase as m
from app.services.service import Service, ServiceError, public

log = logging.getLogger(__name__)

MAX_STEPS = 6  # most tool round-trips for one message


@dataclass
class Turn:
    text: str | None = None
    calls: list = field(default_factory=list)  # [{"name": ..., "args": {...}}]
    usage: dict = field(default_factory=dict)  # tokens this model call used: input, output, cached


class Session(Protocol):
    """One conversation with a model: the first answer, then answers to tool results."""

    def first(self) -> Turn: ...

    def send_results(self, results: list[JsonDict]) -> Turn: ...


class Model(Protocol):
    """Anything that can start a Session: GeminiModel in the app, FakeModel in the tests."""

    def start(self, system: str, history: list[tuple[str, str]], declarations: list[JsonDict]) -> Session: ...


# ---------------------------------------------------------------- Gemini (the only SDK-specific part)
def _upper_types(schema: Any) -> Any:
    """Our tool schemas use JSON-style lowercase types; the Gemini SDK expects uppercase."""
    if isinstance(schema, dict):
        return {k: (v.upper() if k == "type" and isinstance(v, str) else _upper_types(v)) for k, v in schema.items()}
    if isinstance(schema, list):
        return [_upper_types(v) for v in schema]
    return schema


class GeminiModel:
    def __init__(self, api_key: str, model: str) -> None:
        from google import genai
        from google.genai import types

        self.types = types
        self.client = genai.Client(api_key=api_key)
        self.model = model

    def start(self, system: str, history: list[tuple[str, str]], declarations: list[JsonDict]) -> "GeminiSession":
        return GeminiSession(self, system, history, declarations)


class GeminiSession:
    def __init__(
        self, owner: GeminiModel, system: str, history: list[tuple[str, str]], declarations: list[JsonDict]
    ) -> None:
        t = owner.types
        self.owner, self.t = owner, t
        self.contents = [t.Content(role=role, parts=[t.Part(text=text)]) for role, text in history]
        declarations = [_upper_types(d) for d in declarations]
        self.config = t.GenerateContentConfig(
            system_instruction=system,
            tools=[t.Tool(function_declarations=declarations)],
            temperature=0.2,
            automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True),  # we run the tools ourselves
        )

    def _ask(self) -> Turn:
        resp = self.owner.client.models.generate_content(
            model=self.owner.model, contents=self.contents, config=self.config
        )
        um = getattr(resp, "usage_metadata", None)
        usage = {
            "input": getattr(um, "prompt_token_count", 0) or 0,
            "output": (getattr(um, "candidates_token_count", 0) or 0) + (getattr(um, "thoughts_token_count", 0) or 0),
            "cached": getattr(um, "cached_content_token_count", 0) or 0,
        }
        cand = resp.candidates[0] if resp.candidates else None
        if cand is None or cand.content is None or not cand.content.parts:
            return Turn(usage=usage)
        self.contents.append(cand.content)  # keep the model's turn exactly as returned
        parts: list[Any] = list(cand.content.parts)  # Gemini's own types, read loosely
        calls = [
            {"name": p.function_call.name, "args": dict(p.function_call.args or {})}
            for p in parts
            if getattr(p, "function_call", None)
        ]
        text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False)).strip()
        return Turn(text=text or None, calls=calls, usage=usage)

    def first(self) -> Turn:
        return self._ask()

    def send_results(self, results: list[JsonDict]) -> Turn:
        parts = [self.t.Part.from_function_response(name=r["name"], response=r["response"]) for r in results]
        self.contents.append(self.t.Content(role="user", parts=parts))
        return self._ask()


# ---------------------------------------------------------------- output guardrail
_ID_IN_PARENS = re.compile(r"\s*\((?:chart\s+)?id[:\s#]*\d+\)", re.I)
_ID_REF = re.compile(r"\b(?:chart\s+)?id[:\s#]*(\d+)\b", re.I)


def scrub_reply(text: str | None, charts: list[JsonDict]) -> str:
    """Output guardrail: users never see internal ids. "(id 43)" is dropped; "chart id 43" becomes the chart's name."""
    names = {c["id"]: contexts.clean(c["name"]) for c in charts}
    text = _ID_IN_PARENS.sub("", text or "")
    return _ID_REF.sub(lambda mt: f'"{names[int(mt.group(1))]}"' if int(mt.group(1)) in names else "that chart", text)


# every tool that creates a proposal: it gets the open dashboard, Gemini's arguments and the user's message.
# The dashboard always comes from the page the user has open, never from Gemini.
PROPOSERS = {
    "propose_change": lambda s, u, d, a, msg: s.propose(
        u, d, a.get("chart_id"), a.get("field"), a.get("new_value"), request_text=msg
    ),
    "propose_sql": lambda s, u, d, a, msg: s.propose_sql(
        u, d, a.get("chart_id"), a.get("new_sql"), a.get("explain"), request_text=msg
    ),
    "propose_filter": lambda s, u, d, a, msg: s.propose_filter(
        u, d, a.get("filter_name"), a.get("new_value"), request_text=msg
    ),
    "propose_layout": lambda s, u, d, a, msg: s.propose_layout(
        u, d, a.get("chart_id"), a.get("action"), request_text=msg
    ),
    "propose_duplicate_chart": lambda s, u, d, a, msg: s.propose_duplicate_chart(
        u,
        d,
        a.get("chart_id"),
        a.get("new_title"),
        a.get("new_display"),
        request_text=msg,
        new_sql=a.get("new_sql"),
        explain=a.get("explain"),
        is_new_chart=bool(a.get("is_new_chart")),
    ),
    "propose_duplicate_dashboard": lambda s, u, d, a, msg: s.propose_duplicate_dashboard(
        u, d, a.get("new_name"), request_text=msg
    ),
}


def _clean_args(args: JsonDict | None) -> JsonDict:
    """Gemini may send whole numbers as 41.0; make ids real integers."""
    fixed = {}
    for k, v in (args or {}).items():
        fixed[k] = int(v) if k in ("chart_id", "dashboard_id") and isinstance(v, float) and v.is_integer() else v
    return fixed


# read tools that take a dashboard_id. Gemini is never told the id (and has been seen to guess one),
# so it is always set to the dashboard the user has open.
DASHBOARD_TOOLS = {
    d["name"] for d in tools.TOOL_DECLARATIONS if "dashboard_id" in (d.get("parameters") or {}).get("properties", {})
}


# ---------------------------------------------------------------- the loop
class Agent:
    def __init__(self, model: Model, context_version: str | None = None) -> None:
        self.model = model
        self.context_version = context_version  # None: CONTEXT_VERSION from .env

    def handle(self, service: Service, user_id: int, dashboard_id: int, message: str) -> JsonDict:
        ctx = service.context(user_id, [dashboard_id])  # Gemini can only see this one dashboard
        version = self.context_version or contexts.current()
        built = contexts.build(version, service, user_id, dashboard_id, ctx)
        charts = built.charts
        usage: dict[str, Any] = {
            "context_version": version,
            "model_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
        }

        def counted(turn: Turn) -> Turn:
            usage["model_calls"] += 1
            for k in ("input", "output", "cached"):
                usage[k + "_tokens"] += (turn.usage or {}).get(k, 0)
            return turn

        def done(**out: Any) -> JsonDict:
            return dict(out, steps=steps, usage=usage)

        session = self.model.start(built.system, built.history, built.declarations)
        turn = counted(session.first())
        steps = []  # every tool call, for evals and traces
        for _ in range(MAX_STEPS):
            if not turn.calls:
                return done(
                    reply=scrub_reply(turn.text, charts)
                    or "Sorry, I did not catch that. Could you say it another way?",
                    proposal=None,
                )
            results = []
            for call in turn.calls:
                args = _clean_args(call["args"])
                if call["name"] in DASHBOARD_TOOLS:
                    args["dashboard_id"] = dashboard_id
                if call["name"] in PROPOSERS:
                    try:
                        p = PROPOSERS[call["name"]](service, user_id, dashboard_id, args, message)
                    except ServiceError as e:  # tell Gemini why, so it can ask the user or fix it
                        steps.append({"tool": call["name"], "args": args, "error": e.message})
                        results.append({"name": call["name"], "response": {"error": e.message}})
                        continue
                    steps.append({"tool": call["name"], "args": args, "error": None})
                    return done(
                        reply=f"I've prepared a preview. {public(p)['summary'].rstrip('. ')}. "
                        "Compare Before and After, then Approve or Reject.",
                        proposal=p,
                    )
                response = tools.run_tool(ctx, call["name"], args)
                steps.append({"tool": call["name"], "args": args, "error": response.get("error")})
                results.append({"name": call["name"], "response": response})
            turn = counted(session.send_results(results))
        return done(reply="Sorry, I could not work that out. Please try asking in a simpler way.", proposal=None)


# ---------------------------------------------------------------- entry point used by the web app
_agent = None


def handle(service: Service, user_id: int, dashboard_id: int, message: str) -> JsonDict:
    """Never raises: failures become a friendly reply, with the real error kept for the trace."""
    global _agent
    key, model = os.environ.get("GEMINI_API_KEY"), os.environ.get("GEMINI_MODEL")
    if not key or not model:
        return {
            "reply": "The assistant is not set up yet: GEMINI_API_KEY and GEMINI_MODEL are missing in .env.",
            "proposal": None,
            "error": "not configured",
            "model": model,
        }
    try:
        if _agent is None:
            _agent = Agent(GeminiModel(key, model))
        return dict(_agent.handle(service, user_id, dashboard_id, message), model=model)
    except m.MetabaseError as e:
        log.warning("chat turn failed: Metabase error: %s", e)
        return {
            "reply": "I could not reach the dashboards just now. Please try again in a moment.",
            "proposal": None,
            "error": f"Metabase: {str(e)[:500]}",
            "model": model,
        }
    except Exception as e:  # model down, quota, bad reply...
        log.exception("chat turn failed: %s", type(e).__name__)
        return {
            "reply": "The assistant is temporarily unavailable. Please try again in a moment.",
            "proposal": None,
            "error": f"{type(e).__name__}: {str(e)[:500]}",
            "model": model,
        }
