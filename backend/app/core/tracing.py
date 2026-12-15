"""Traces of every chat in Arize Phoenix (self-hosted: infra/phoenix), and scores from real use.

Off unless PHOENIX_URL is set in .env (e.g. http://127.0.0.1:6006). It never slows down or breaks a chat:
  - spans go out in the background (OpenTelemetry batch exporter); if Phoenix is down they are dropped
  - scores (approved, undone, thumbs...) are posted from one background thread, with a short timeout
Our own database stays the source of truth: the Usage page reads it, Phoenix is for looking into single chats
and comparing eval runs.

Span attributes follow OpenInference (the format Phoenix reads): openinference.span.kind, input.value,
llm.token_count.*, session.id, user.id, metadata...
"""

import json
import logging
import os
import queue
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

log = logging.getLogger(__name__)

PROJECT = "dashboard-assistant"  # Phoenix project for the app's chats (PHOENIX_PROJECT in .env)
EVAL_PROJECT = "assistant-evals"  # the eval runs' own traces, so they never mix with real use
MAX_TEXT = 100_000  # longest text kept on one attribute (the first Gemini call carries the whole context)

# span kinds Phoenix knows
AGENT, LLM, TOOL, CHAIN = "AGENT", "LLM", "TOOL", "CHAIN"

_tracer: trace.Tracer = trace.NoOpTracer()
_provider: Any = None
_scores: Callable[[dict[str, Any]], None] | None = None
_poster: "_ScorePoster | None" = None


def enabled() -> bool:
    return _provider is not None


def setup(
    url: str | None = None,
    project: str | None = None,
    exporter: Any = None,
    score_sink: Callable[[dict[str, Any]], None] | None = None,
) -> bool:
    """Start sending traces. Tests pass an in-memory exporter and a list's append as score_sink."""
    global _tracer, _provider, _scores, _poster
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    url = (url if url is not None else os.environ.get("PHOENIX_URL") or "").rstrip("/")
    if not url and exporter is None:
        return False
    shutdown()
    if exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        processor: Any = BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{url}/v1/traces", timeout=3))
    else:
        processor = SimpleSpanProcessor(exporter)
    name = project or os.environ.get("PHOENIX_PROJECT") or PROJECT
    _provider = TracerProvider(
        resource=Resource.create({"openinference.project.name": name, "service.name": "dashboard-assistant"})
    )
    _provider.add_span_processor(processor)
    _tracer = _provider.get_tracer("dashboard-assistant")
    _poster = _ScorePoster(url) if url and score_sink is None else None
    _scores = score_sink or (_poster.put if _poster else None)
    log.info("tracing to Phoenix: %s (project %s)", url or "in-memory", name)
    return True


def shutdown() -> None:
    """Send what is waiting, then stop (app shutdown, end of an eval run)."""
    global _tracer, _provider, _scores, _poster
    if _provider is not None:
        try:
            _provider.shutdown()
        except Exception as e:  # Phoenix down: what is left is dropped
            log.warning("tracing shutdown: %s", e)
    if _poster is not None:
        _poster.close()
    _tracer, _provider, _scores, _poster = trace.NoOpTracer(), None, None, None


def _value(v: Any) -> Any:
    if isinstance(v, (str, bool, int, float)):
        return v[:MAX_TEXT] if isinstance(v, str) else v
    if isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v):
        return list(v)
    return json.dumps(v, default=str)[:MAX_TEXT]


def attrs(s: Span, values: dict[str, Any]) -> None:
    """Set attributes; None is skipped, dicts and lists of non-strings become JSON."""
    for k, v in values.items():
        if v is not None:
            s.set_attribute(k, _value(v))


@contextmanager
def span(name: str, kind: str, values: dict[str, Any] | None = None) -> Iterator[Span]:
    """One step of a chat. An exception marks it failed and goes on up."""
    with _tracer.start_as_current_span(name, attributes={"openinference.span.kind": kind}) as s:
        attrs(s, values or {})
        yield s


def failed(s: Span, error: str) -> None:
    s.set_status(Status(StatusCode.ERROR, error[:500]))


def ref(s: Span) -> str | None:
    """The span's trace id as Phoenix shows it (32 hex characters); None when tracing is off."""
    c = s.get_span_context()
    return format(c.trace_id, "032x") if c.is_valid else None


def llm_values(model: str | None, usage: dict[str, Any], cost: float | None) -> dict[str, Any]:
    """Token and cost attributes of one model call (usage: input, output, cached)."""
    inp, out = usage.get("input", 0) or 0, usage.get("output", 0) or 0
    maker = (model or "").split("/", 1)[0] if "/" in (model or "") else "gemini"
    return {
        "llm.provider": {"gemini": "google"}.get(maker, maker),
        "llm.system": maker,
        "llm.model_name": model,
        "llm.token_count.prompt": inp,
        "llm.token_count.completion": out,
        "llm.token_count.total": inp + out,
        "llm.token_count.prompt_details.cache_read": usage.get("cached", 0) or 0,
        "llm.cost.total": cost,
    }


# ---------------------------------------------------------------- scores from real use
def score(
    trace_ref: str | None,
    name: str,
    label: str,
    value: float | None = None,
    explanation: str | None = None,
    annotator: str = "HUMAN",
) -> None:
    """Attach a score to a chat's trace in Phoenix: "outcome" approved/undone, "user_feedback" good/bad...
    The same name on the same trace replaces the earlier one (approved, then undone)."""
    if not trace_ref or _scores is None:
        return
    result: dict[str, Any] = {"label": label}
    if value is not None:
        result["score"] = value
    if explanation:
        result["explanation"] = explanation[:1000]
    _scores({"trace_id": trace_ref, "name": name, "annotator_kind": annotator, "result": result, "identifier": ""})


class _ScorePoster:
    """Posts scores to Phoenix from one background thread, so a request never waits on it."""

    def __init__(self, url: str) -> None:
        self.url = f"{url}/v1/trace_annotations"
        self.q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=1000)
        self.last_warning = 0.0
        self.thread = threading.Thread(target=self._run, name="phoenix-scores", daemon=True)
        self.thread.start()

    def close(self, wait: float = 5) -> None:
        """Send what is waiting (up to `wait` seconds), then stop the thread."""
        try:
            self.q.put(None, timeout=1)
        except queue.Full:
            pass
        self.thread.join(wait)

    def put(self, item: dict[str, Any]) -> None:
        try:
            self.q.put_nowait(item)
        except queue.Full:  # Phoenix has been down a long time: drop
            pass

    def _run(self) -> None:
        import requests

        stop = False
        while not stop:
            first = self.q.get()
            if first is None:
                return
            batch = [first]
            time.sleep(1)  # the trace itself is exported in the background: give it a moment to land first
            while not self.q.empty() and len(batch) < 100:
                item = self.q.get_nowait()
                if item is None:
                    stop = True
                    break
                batch.append(item)
            try:
                requests.post(self.url, json={"data": batch}, params={"sync": "false"}, timeout=3).raise_for_status()
            except Exception as e:
                if time.time() - self.last_warning > 300:  # once in five minutes is enough
                    self.last_warning = time.time()
                    log.warning("Phoenix scores not sent (%d): %s", len(batch), e)
