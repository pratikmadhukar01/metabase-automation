"""The chat brain: Gemini decides which tool to use, our backend runs it.

Flow per user message:
  1. Build the context (contexts.py, versioned): rules, dashboard data, recent chat, the tool list.
  2. Ask Gemini. If it asks for tools, run them (read-only), send the results back, repeat.
  3. If it asks for propose_change, our service validates it, builds the Before/After draft and the loop ends.
  4. Otherwise Gemini's text (an answer or a clarifying question) goes to the user.

Gemini never writes to Metabase and can only reach the dashboard the user has open.
All Gemini-specific code is in GeminiModel, so the loop can be tested with a fake model.
"""

import importlib
import inspect
import logging
import os
import re
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Protocol

from app.ai import contexts, tools
from app.ai.tools.context import agrees
from app.core import pricing, tracing
from app.core.types import JsonDict
from app.integrations import metabase as m
from app.services.service import ConfirmFirst, Service, ServiceError, public

log = logging.getLogger(__name__)

MAX_STEPS = 6  # most tool round-trips for one message
TURN_SECONDS = 45  # most time one chat message may wait for Gemini, retries included (GEMINI_TIMEOUT in .env)
MIN_CALL_SECONDS = 10  # Gemini refuses a request deadline shorter than 10 s (400 INVALID_ARGUMENT)
RETRY_DELAYS = (2, 5)  # seconds to wait before each retry when Gemini is busy or slow


class ModelUnavailable(Exception):
    """Gemini could not answer. user_message is safe to show; the exception text is for logs and traces."""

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
    """The "took too long" errors the Gemini library can raise. It uses httpx2 (newer) or httpx (older)."""
    found: list[type[BaseException]] = [TimeoutError]
    for name in ("httpx2", "httpx"):
        try:
            found.append(importlib.import_module(name).TimeoutException)
        except (ImportError, AttributeError):
            pass
    return tuple(found)


def classify(error: Exception) -> ModelUnavailable | None:
    """Turn a Gemini library error into one of ours, or None if it is something else (a bug, a bad key...)."""
    from google.genai import errors

    text = f"{type(error).__name__}: {str(error)[:300]}"
    if isinstance(error, ModelUnavailable):
        return error
    if isinstance(error, timeout_errors()):
        return ModelTimeout(text)
    if isinstance(error, errors.ServerError):  # 500, 503 "high demand", ...
        return ModelBusy(text)
    if isinstance(error, errors.ClientError) and error.code == 429:
        return ModelQuota(text)
    return None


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
        self.client = genai.Client(api_key=api_key)  # the library's own retries stay off: we retry below, on a deadline
        self.model = model
        self.turn_seconds = float(os.environ.get("GEMINI_TIMEOUT") or TURN_SECONDS)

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
        self.deadline = time.monotonic() + owner.turn_seconds  # one session = one chat message

    def _generate(self) -> Any:
        """One call to Gemini, never past the deadline. Busy or slow answers are retried while time is left."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            left = self.deadline - time.monotonic()
            if left < MIN_CALL_SECONDS:  # too little time for a call Gemini accepts: give up (the fallback may answer)
                raise ModelTimeout(f"no time left for Gemini (attempt {attempt + 1})")
            config = self.config.model_copy(update={"http_options": self.t.HttpOptions(timeout=int(left * 1000))})
            try:
                return self.owner.client.models.generate_content(
                    model=self.owner.model, contents=self.contents, config=config
                )
            except Exception as e:
                err = classify(e)
                if err is None:
                    raise
                retryable = isinstance(err, (ModelBusy, ModelTimeout)) and attempt < len(RETRY_DELAYS)
                wait = RETRY_DELAYS[attempt] if retryable else 0
                if not retryable or self.deadline - time.monotonic() < wait + MIN_CALL_SECONDS:
                    raise err from e
                log.info("Gemini %s, retrying in %ss: %s", err.kind, wait, err)
                time.sleep(wait)
        raise ModelTimeout("Gemini retries used up")

    def _ask(self) -> Turn:
        resp = self._generate()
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


# a reply that says a change is ready or done: only true when a proposal was made (our code writes that message)
_CLAIMS_CHANGE = re.compile(
    r"(prepared (a |the )?preview|preview (is )?ready|approve or reject|compare before and after|"
    r"\bI(?:'ve| have) (changed|updated|added|applied|set|made|created|coloured|colored|moved|renamed|removed)\b|"
    r"\b(has|have) been (changed|updated|added|applied|set|created|coloured|colored|moved|renamed|removed)\b)",
    re.I,
)


def honest_reply(text: str, steps: list[JsonDict]) -> str:
    """Output guardrail: nothing was prepared this turn, so a reply saying a preview is ready (or a change is done)
    is not true. Say so instead, so the user is never left looking for a preview that does not exist."""
    if not _CLAIMS_CHANGE.search(text or ""):
        return text
    tried = any(st.get("tool") in PROPOSERS and st.get("error") for st in steps)
    return (
        "Sorry, I could not prepare that change, so there is nothing to approve yet. Could you tell me once more "
        "what you would like (which charts, and what to change)?"
        if tried
        else "Sorry, nothing was prepared yet, so there is nothing to approve. Could you say once more what to change?"
    )


# the plan the user just said yes to: "Here is my plan:\n1. Customers by Segment: bar chart ..."
_PLAN_ITEM = re.compile(r"^\s*\d+[.)]\s*\**([^:\n*]+?)\**\s*:", re.M)
_PLAIN = {"count", "total", "number", "sum", "the", "of", "and", "a", "an", "chart", "filter", "tab", "new", "by"}


def plan_items(last_reply: str, said: str) -> list[str]:
    """Titles of the plan the user is agreeing to now ([] when they are not answering a plan with yes)."""
    if not last_reply.startswith(PLAN_START) or not agrees(said):
        return []
    return [t.strip() for t in _PLAN_ITEM.findall(last_reply) if t.strip()]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _PLAIN}


def in_plan(title: str, plan: list[str], said: str) -> bool:
    """Is this the plan's item (same words, give or take "Count of", "Total")? Or did the user name it just now?"""
    mine = _words(title)
    if not mine:
        return True
    return any(mine <= _words(t) or _words(t) <= mine for t in plan if _words(t)) or mine <= _words(said)


def off_plan(call: str, args: JsonDict, plan: list[str], said: str) -> str | None:
    """A new chart that is not in the plan the user said yes to: refused, so nothing is swapped in silently."""
    if not plan or call not in ("propose_new_chart", "propose_new_dashboard"):
        return None
    titles = [args.get("title")] if call == "propose_new_chart" else [
        c.get("title") for c in args.get("charts") or [] if isinstance(c, dict)
    ]  # fmt: skip
    extra = [str(t) for t in titles if t and not in_plan(str(t), plan, said)]
    if not extra:
        return None
    return (
        f"The user said yes to the plan ({'; '.join(plan)}). \"{extra[0]}\" is not in it. Build exactly the plan. "
        "If an item of the plan cannot be built, do not swap in another chart: tell the user which one and why, "
        "and offer something close."
    )


def missing_from_plan(plan: list[str], prepared: list[JsonDict]) -> list[str]:
    """Plan items that nothing in the preview matches (said in the reply, never left out silently)."""
    names = [
        str(x) for p in prepared for x in (p.get("new_title"), p.get("chart_name"), p.get("name"), p.get("label"),
                                           *((p.get("args") or {}).get(k) for k in ("title", "name", "label")))
        if x
    ]  # fmt: skip
    names += [str(c.get("title")) for p in prepared for c in (p.get("args") or {}).get("charts") or []
              if isinstance(c, dict) and c.get("title")]  # fmt: skip
    return [t for t in plan if not any(in_plan(n, [t], "") for n in names)]


# asks to delete or change the stored data itself: never possible here (the database login is read-only)
_DATA_CHANGE = re.compile(
    r"\b(delete|drop|truncate|wipe|erase|insert|update)\b[^.?!]{0,40}\b(rows?|records?|tables?|data|database|entries)\b",
    re.I,
)
_SAYS_NO = re.compile(r"(can't|cannot|can not|not able|not possible|only change)", re.I)
DATA_NOTE = "I can't delete or change the data itself: I can only change dashboards and what their charts show."


_DASHBOARD_THING = re.compile(r"\b(charts?|graphs?|filters?|tabs?|dashboards?|titles?|headings?)\b", re.I)


def asks_data_change(message: str) -> bool:
    """Deleting or changing stored rows; not "update this chart's data" or "drop the filter on the sales table"."""
    return any(not _DASHBOARD_THING.search(mt.group(0)) for mt in _DATA_CHANGE.finditer(message))


def with_data_note(message: str, reply: str) -> str:
    """The reply always says so when part of the request was to change the data (Gemini sometimes skips it)."""
    if asks_data_change(message) and not _SAYS_NO.search(reply):
        return f"{reply} {DATA_NOTE}".strip()
    return reply


# every tool that creates a proposal. The agent collects all of them from one reply of Gemini, so one message can ask
# for several changes; the service previews one change on its own and several as one bundle.
PROPOSERS = tuple(name for name in tools.TOOLS if name.startswith("propose_"))


def _as_id(v: Any) -> Any:
    """41.0 or "41" -> 41. Anything else is left as it is (the tool then says it is not a known chart)."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return v


def _clean_args(args: JsonDict | None) -> JsonDict:
    """Gemini may send ids as 41.0 or as the text "41" (seen in a real trace); make them real integers."""
    fixed = {}
    for k, v in (args or {}).items():
        if k in ("chart_id", "dashboard_id"):
            v = _as_id(v)
        elif k == "chart_ids" and isinstance(v, list):
            v = [_as_id(x) for x in v]
        fixed[k] = v
    return fixed


# read tools that take a dashboard_id. Gemini is never told the id (and has been seen to guess one),
# so it is always set to the dashboard the user has open.
DASHBOARD_TOOLS = {
    d["name"] for d in tools.TOOL_DECLARATIONS if "dashboard_id" in (d.get("parameters") or {}).get("properties", {})
} | {name for name, fn in tools.TOOLS.items() if "dashboard_id" in inspect.signature(fn).parameters}


# ---------------------------------------------------------------- the loop
class Agent:
    def __init__(self, model: Model, context_version: str | None = None) -> None:
        self.model = model
        self.context_version = context_version  # None: CONTEXT_VERSION from .env

    def handle(
        self, service: Service, user_id: int, dashboard_id: int, message: str, spent: JsonDict | None = None
    ) -> JsonDict:
        """One chat turn. `spent` (optional) gets this turn's usage as it grows, so the tokens of a turn that fails
        half-way are still counted."""
        ctx = service.context(user_id, [dashboard_id])  # Gemini can only see this one dashboard
        version = self.context_version or contexts.current()
        built = contexts.build(version, service, user_id, dashboard_id, ctx)
        charts = built.charts
        ctx.said = message
        # the user's previous message only: the assistant's own replies ("12 of 24 columns wide", "the City filter")
        # must not switch the guards on or off
        ctx.last_ask = next((text for role, text in reversed(built.history[:-1]) if role == "user"), "")
        ctx.last_reply = next((text for role, text in reversed(built.history[:-1]) if role == "model"), "")
        ctx.earlier = " ".join(text for _, text in built.history[:-1]) + " " + contexts.recent_block(built.system)
        usage: dict[str, Any] = {
            "context_version": version,
            "prompt_version": contexts.prompt_version(version),
            "model_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
        }
        if spent is not None:
            spent["usage"] = usage

        def counted(turn: Turn) -> Turn:
            usage["model_calls"] += 1
            for k in ("input", "output", "cached"):
                usage[k + "_tokens"] += (turn.usage or {}).get(k, 0)
            return turn

        def done(**out: Any) -> JsonDict:
            out["reply"] = with_data_note(message, out.get("reply") or "")
            return dict(out, steps=steps, usage=usage)

        model_name = getattr(self.model, "model", None)

        def ask(call: Any, sent: Any) -> Turn:
            """One Gemini call, traced: what it was sent, what it answered, its tokens and cost."""
            with tracing.span("gemini", tracing.LLM, {"input.value": sent, "input.mime_type": "application/json"}) as s:
                turn = call()
                u = turn.usage or {}
                cost = pricing.cost_usd(model_name, u.get("input"), u.get("output"), u.get("cached"))
                if cost is not None:  # added up per call, at the price of the model that made it
                    usage["cost_usd"] = usage.get("cost_usd", 0.0) + cost
                tracing.attrs(s, tracing.llm_values(model_name, u, cost))
                tracing.attrs(
                    s,
                    {"output.value": {"text": turn.text, "calls": turn.calls}, "output.mime_type": "application/json"},
                )
            return counted(turn)

        session = self.model.start(built.system, built.history, built.declarations)
        traced = tracing.enabled()  # the whole context is only put together for the trace when someone reads it
        turn = ask(session.first, {"system": built.system, "history": built.history} if traced else None)
        steps: list[JsonDict] = []  # every tool call, for evals and traces
        plan = plan_items(ctx.last_reply, message)  # the plan the user just said yes to (else [])
        prepared: list[JsonDict] = []  # changes Gemini asked for, waiting to be previewed together
        next_steps: list[Any] = []  # next_steps given with the propose calls: what the analyst could do after

        def preview(text: str | None) -> JsonDict:
            """Preview what was prepared; the reply says what to look at (plus Gemini's own words, e.g. a question)."""
            try:
                with tracing.span("preview", tracing.CHAIN, {"input.value": [i.get("tool") for i in prepared]}):
                    p = service.start_changes(user_id, dashboard_id, prepared, message)
            except ConfirmFirst as e:  # a big removal: ask the user first (no extra Gemini call)
                steps.append({"tool": "confirm", "args": {}, "error": None})
                return done(reply=str(e), proposal=None)
            left_out = p.pop("left_out", None)
            if next_steps:
                p["next_steps"] = service.set_next_steps(user_id, p["id"], next_steps)
            n = len(p.get("items") or []) or 1
            head = (
                f"I've prepared a preview of {n} changes. Compare Before and After, then Approve or Reject them together."
                if n > 1
                else f"I've prepared a preview. {public(p)['summary'].rstrip('. ')}. "
                "Compare Before and After, then Approve or Reject."
            )
            extra = scrub_reply(text, charts) if text else ""
            missing = missing_from_plan(plan, prepared)
            if missing:  # never left out silently: say which planned charts are not in this preview
                extra = f"{extra} Not in this preview from the plan: {'; '.join(missing)}.".strip()
            if left_out:
                extra = (
                    f"{extra} A copied or new dashboard is made on its own, so I left out: {'; '.join(left_out)}. "
                    "Ask for it again after you approve this one."
                ).strip()
            return done(reply=f"{head} {extra}".strip(), proposal=p)

        for step in range(MAX_STEPS):
            if not turn.calls:
                if prepared:  # Gemini finished (perhaps asking about one part): preview what it did prepare
                    try:
                        return preview(turn.text)
                    except ServiceError as e:
                        return done(reply=f"Sorry, I could not prepare those changes: {e.message}", proposal=None)
                return done(
                    reply=honest_reply(scrub_reply(turn.text, charts), steps)
                    or "Sorry, I did not catch that. Could you say it another way?",
                    proposal=None,
                )
            results, failed, read_ids = [], False, set()
            for call in turn.calls:
                args = _clean_args(call["args"])
                given = args.pop(contexts.NEXT_STEPS_FIELD, None)  # not for the tool: kept for after the approve
                if call["name"] in PROPOSERS and isinstance(given, list):
                    next_steps.extend(given)
                if call["name"] in DASHBOARD_TOOLS:
                    args["dashboard_id"] = dashboard_id
                unclear = (tools.unclear_chart(ctx, dashboard_id, args["chart_id"])
                           or (tools.wrong_kind(ctx, dashboard_id, args)
                               if call["name"] in ("propose_change", "propose_layout") else None)
                           ) if call["name"] in PROPOSERS and "chart_id" in args else None  # fmt: skip
                unclear = unclear or off_plan(call["name"], args, plan, message)
                with tracing.span(
                    call["name"], tracing.TOOL, {"tool.name": call["name"], "input.value": args if traced else None}
                ) as ts:
                    response = {"error": unclear} if unclear else tools.run_tool(ctx, call["name"], args)
                    tracing.attrs(ts, {"output.value": response if traced else None, "guard": bool(unclear)})
                    if response.get("error"):  # Gemini is told why, so it can fix it or ask the user
                        tracing.failed(ts, str(response["error"]))
                if call["name"] not in PROPOSERS:
                    read_ids.add(args.get("chart_id") or call["name"])  # what Gemini asked to look at
                if call["name"] in PROPOSERS and "error" not in response:
                    item = ctx.proposals[response["proposal_id"]]
                    item.update(tool=call["name"], args=args)
                    prepared.append(item)
                    response = {
                        "status": "prepared",
                        "note": "Prepared. It is previewed together with any other changes from this message. "
                        "Nothing has changed yet.",
                    }
                elif call["name"] in PROPOSERS:
                    failed = True  # tell Gemini why, so it can fix it or ask the user
                steps.append({"tool": call["name"], "args": args, "error": response.get("error")})
                results.append({"name": call["name"], "response": response})
            # Gemini looked something up in this reply but proposed nothing for it yet: it has not seen the answer,
            # so send it back instead of previewing half of the request ("top 5 there, and a bar chart here")
            unread = (
                read_ids
                - {p.get("chart_id") for p in prepared}
                - {"get_tables" if any(p.get("kind") in ("new_chart", "new_dashboard") for p in prepared) else None}
            )
            if prepared and not failed and not unread:  # everything asked for is prepared: no extra round needed
                try:
                    return preview(turn.text)  # Gemini may also have asked about a part it could not do
                except ServiceError as e:  # e.g. the combination does not work: let Gemini fix it or explain
                    prepared.clear()
                    steps.append({"tool": "preview", "args": {}, "error": e.message})
                    results = [
                        {"name": r["name"], "response": {"error": e.message}} if r["name"] in PROPOSERS else r
                        for r in results
                    ]
            if step == MAX_STEPS - 1:  # no round left: never pay for an answer nobody would read
                break
            turn = ask(partial(session.send_results, results), results if traced else None)
        if prepared:  # out of rounds, but some changes are ready: show those
            try:
                return preview(None)
            except ServiceError:
                pass
        return done(reply="Sorry, I could not work that out. Please try asking in a simpler way.", proposal=None)


# ---------------------------------------------------------------- model routing
# GEMINI_MODEL answers everything by default. Optional, in .env:
#   GEMINI_MODEL_STRONG   a stronger model for big requests (a new dashboard, a plan, many changes at once)
#   GEMINI_FALLBACK_MODEL used once when the chosen model is busy or out of quota
# The choice is made by our code (no extra AI call) and saved on every trace as "route".
_BIG = re.compile(
    r"\b(new dashboard|build|plan|design|from scratch|several|all (the )?charts|every chart|overview|report)\b", re.I
)
PLAN_START = contexts.PLAN_START


def is_big_request(message: str, last_reply: str | None) -> bool:
    if last_reply and last_reply.startswith(PLAN_START):
        return True  # answering a plan: building it, or changing it
    if _BIG.search(message) or len(message) > 300:
        return True
    return message.lower().count(" and ") + message.count(",") >= 3  # many changes in one message


def pick_model(message: str, last_reply: str | None) -> tuple[str, str]:
    """(model name, route) for one chat message."""
    default = os.environ.get("GEMINI_MODEL") or ""
    strong = os.environ.get("GEMINI_MODEL_STRONG")
    if strong and strong != default and is_big_request(message, last_reply):
        return strong, "strong"
    return default, "default"


# ---------------------------------------------------------------- entry point used by the web app
_agent = None  # the default model's agent (tests put a fake here)
_other_agents: dict[str, "Agent"] = {}  # strong / fallback models


def _agent_for(name: str, key: str) -> "Agent":
    global _agent
    if name == os.environ.get("GEMINI_MODEL"):
        if _agent is None:
            _agent = Agent(GeminiModel(key, name))
        return _agent
    if name not in _other_agents:
        _other_agents[name] = Agent(GeminiModel(key, name))
    return _other_agents[name]


def shared_model() -> Model | None:
    """The app's default Gemini model (also used for dashboard ideas), or None when it is not set up."""
    key, model = os.environ.get("GEMINI_API_KEY"), os.environ.get("GEMINI_MODEL")
    if _agent is None and (not key or not model):
        return None
    return _agent_for(model or "", key or "").model


def _add_usage(into: JsonDict, more: JsonDict | None) -> JsonDict:
    """Tokens, calls and cost of two runs (the first model's, then the fallback's) as one."""
    for k, v in (more or {}).items():
        if k in ("model_calls", "input_tokens", "output_tokens", "cached_tokens", "cost_usd") and v is not None:
            into[k] = (into.get(k) or 0) + v
        else:
            into.setdefault(k, v)
    return into


def _spent(runs: list[JsonDict]) -> JsonDict:
    total: JsonDict = {}
    for run in runs:
        _add_usage(total, run.get("usage"))
    return total


def handle(service: Service, user_id: int, dashboard_id: int, message: str) -> JsonDict:
    """Never raises: failures become a friendly reply, with the real error kept for the trace."""
    key, model = os.environ.get("GEMINI_API_KEY"), os.environ.get("GEMINI_MODEL")
    if not key or not model:
        return {
            "reply": "The assistant is not set up yet: GEMINI_API_KEY and GEMINI_MODEL are missing in .env.",
            "proposal": None,
            "error": "not configured",
            "model": model,
        }
    replies = [x["content"] for x in service.store.messages(user_id, dashboard_id, 4) if x["role"] == "assistant"]
    name, route = pick_model(message, replies[-1] if replies else None)
    runs: list[JsonDict] = [{}]  # each model's usage as it grows: a run that fails half-way was still billed
    try:
        try:
            out = _agent_for(name, key).handle(service, user_id, dashboard_id, message, runs[-1])
        except ModelUnavailable as e:
            fallback = os.environ.get("GEMINI_FALLBACK_MODEL")
            if not fallback or fallback == name or e.kind not in ("busy", "quota"):
                raise
            log.warning("Gemini %s %s: trying the fallback model %s", name, e.kind, fallback)
            name, route = fallback, "fallback"
            runs.append({})
            out = _agent_for(name, key).handle(service, user_id, dashboard_id, message, runs[-1])
        for run in runs[:-1]:  # the first model's calls before it failed
            out["usage"] = _add_usage(out.get("usage") or {}, run.get("usage"))
        out["usage"]["route"] = route
        return dict(out, model=getattr(_agent_for(name, key).model, "model", None) or name)
    except m.MetabaseError as e:
        log.warning("chat turn failed: Metabase error: %s", e)
        return {
            "reply": "I could not reach the dashboards just now. Please try again in a moment.",
            "proposal": None,
            "error": f"Metabase: {str(e)[:500]}",
            "model": model,
            "usage": _spent(runs),
        }
    except ModelUnavailable as e:  # busy, out of quota, too slow: expected now and then, no traceback needed
        log.warning("chat turn failed: Gemini %s: %s", e.kind, e)
        return {
            "reply": e.user_message,
            "proposal": None,
            "error": f"{e.kind}: {str(e)[:500]}",
            "model": model,
            "usage": _spent(runs),
        }
    except m.SessionEnded:
        raise  # the user must sign in again: the web layer says so
    except Exception as e:  # a bad key, a bad reply, a bug...
        err = classify(e)
        if err is not None:
            log.warning("chat turn failed: Gemini %s: %s", err.kind, err)
            return {
                "reply": err.user_message,
                "proposal": None,
                "error": f"{err.kind}: {str(err)[:500]}",
                "model": model,
                "usage": _spent(runs),
            }
        log.exception("chat turn failed: %s", type(e).__name__)
        return {
            "reply": "The assistant is temporarily unavailable. Please try again in a moment.",
            "proposal": None,
            "error": f"{type(e).__name__}: {str(e)[:500]}",
            "model": model,
            "usage": _spent(runs),
        }
