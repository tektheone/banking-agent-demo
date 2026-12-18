"""``Telemetry``: spans, metrics and cost for one backend process.

One trace per ``/chat`` request::

    chat.request
      coordinator.turn            one per Claude round (a step of the tool-use loop)
        chat <claude model>       one LLM call: tokens, cost, prompt and completion as span events
        agent.call <sub-agent>    one delegation
          chat <openai model>     one LLM call
          tool.call <tool>        one MCP tool call: arguments (never the customer_id), latency, error

Identifiers on spans, metrics and in logs are salted hashes; the raw customer_id never
leaves the process through telemetry. Free text goes through ``Telemetry.text``, the
single place where PII is redacted. With no tracer configured, spans are no-ops and
nothing is exported, but metrics and the cost tracker keep working.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Protocol

from opentelemetry import trace
from opentelemetry.trace import NoOpTracer, Span, Status, StatusCode, Tracer

from bank_backend.telemetry.metrics import Metrics
from bank_backend.telemetry.pricing import PriceTable, load_price_table
from bank_backend.telemetry.redaction import redact_for_telemetry
from bank_backend.telemetry.usage import UsageRow, UsageStore

log = logging.getLogger(__name__)

TRACER_NAME = "bank_backend"
DEFAULT_MAX_CONTENT_CHARS = 8000


class ScopeLike(Protocol):
    customer_id: str
    session_id: str


@dataclass
class _TurnUsage:
    """Usage rows collected during one chat request, written to Redis when it ends."""

    customer_id: str
    session_id: str
    rows: list[UsageRow] = field(default_factory=list)


_current_turn: ContextVar[_TurnUsage | None] = ContextVar("bank_current_turn", default=None)


def _json(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False, sort_keys=True)


def _record_error(span: Span, exc: BaseException) -> None:
    """Mark a span failed with the exception's type and its message *redacted*.

    OpenTelemetry's own ``record_exception`` and status-on-exception copy ``str(exc)`` verbatim, and upstream error
    messages can quote a customer's email or card number back; neither the stack trace nor the raw message is kept.
    """
    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
    span.add_event(
        "exception",
        {"exception.type": type(exc).__qualname__, "exception.message": redact_for_telemetry(str(exc))},
    )


class Telemetry:
    def __init__(
        self,
        *,
        tracer: Tracer | None = None,
        prices: PriceTable | None = None,
        metrics: Metrics | None = None,
        usage: UsageStore | None = None,
        hash_key: bytes = b"bank-demo-telemetry",
        max_content_chars: int = DEFAULT_MAX_CONTENT_CHARS,
    ) -> None:
        self.tracer: Tracer = tracer or NoOpTracer()
        self.prices = prices or load_price_table()
        self.metrics = metrics or Metrics()
        self.usage = usage
        self._hash_key = hash_key
        self._max_chars = max_content_chars

    # -- identifiers and text -------------------------------------------------------------------

    def hash_id(self, value: str) -> str:
        return hmac.new(self._hash_key, value.encode(), hashlib.sha256).hexdigest()[:12]

    def text(self, value: str, scope: ScopeLike | None = None) -> str:
        """The one gate for free text going onto a span: scrub the raw customer id, redact, truncate."""
        if scope is not None:
            value = value.replace(scope.customer_id, f"<customer:{self.hash_id(scope.customer_id)}>")
        value = redact_for_telemetry(value)
        if len(value) > self._max_chars:
            value = value[: self._max_chars] + f"... [truncated, {len(value) - self._max_chars} more chars]"
        return value

    def _scope_attrs(self, scope: ScopeLike) -> dict[str, str]:
        session, customer = self.hash_id(scope.session_id), self.hash_id(scope.customer_id)
        return {
            "bank.session": session,
            "bank.customer": customer,
            # Langfuse groups traces by these.
            "langfuse.session.id": session,
            "langfuse.user.id": customer,
        }

    @property
    def recording(self) -> bool:
        return not isinstance(self.tracer, NoOpTracer)

    # -- spans ---------------------------------------------------------------------------------

    @contextmanager
    def _span(self, name: str, kind: str, attributes: dict[str, Any]) -> Iterator[Span]:
        with self.tracer.start_as_current_span(
            name,
            attributes={"bank.span.kind": kind, **attributes},
            record_exception=False,  # both would copy the raw exception text onto the span; see _record_error
            set_status_on_exception=False,
        ) as span:
            try:
                yield span
            except BaseException as exc:
                _record_error(span, exc)
                raise

    @asynccontextmanager
    async def chat_request(self, scope: ScopeLike, message: str) -> AsyncIterator[ChatRequestHandle]:
        """The root span of a /chat request; on exit, writes the request's usage to the usage store."""
        turn = _TurnUsage(scope.customer_id, scope.session_id)
        token = _current_turn.set(turn)
        started = time.perf_counter()
        outcome = "ok"
        attrs = {
            **self._scope_attrs(scope),
            "langfuse.trace.name": "chat",
            "langfuse.observation.input": self.text(message, scope),
        }
        try:
            with self._span("chat.request", "request", attrs) as span:
                try:
                    yield ChatRequestHandle(self, scope, span)
                except BaseException:
                    outcome = "error"
                    raise
        finally:
            _current_turn.reset(token)
            self.metrics.chat_requests.labels(outcome).inc()
            self.metrics.chat_duration.observe(time.perf_counter() - started)
            await self._flush_usage(turn)

    @contextmanager
    def coordinator_turn(self, scope: ScopeLike, step: int) -> Iterator[Span]:
        with self._span(
            "coordinator.turn",
            "coordinator_turn",
            {**self._scope_attrs(scope), "bank.agent": "coordinator", "bank.step": step},
        ) as span:
            yield span

    @contextmanager
    def agent_call(self, scope: ScopeLike, agent: str, request: str) -> Iterator[AgentCallHandle]:
        attrs = {
            **self._scope_attrs(scope),
            "bank.agent": agent,
            "gen_ai.agent.name": agent,
            "langfuse.observation.type": "agent",
            "langfuse.observation.input": self.text(request, scope),
        }
        started = time.perf_counter()
        handle: AgentCallHandle | None = None
        outcome = "error"
        with self._span(f"agent.call {agent}", "agent_call", attrs) as span:
            handle = AgentCallHandle(self, scope, span)
            try:
                yield handle
                outcome = "ok" if handle.ok else "error"
            finally:
                self.metrics.agent_calls.labels(agent, outcome).inc()
                self.metrics.agent_duration.labels(agent).observe(time.perf_counter() - started)

    @contextmanager
    def tool_call(
        self, scope: ScopeLike, agent: str, server: str, tool: str, arguments: dict[str, Any]
    ) -> Iterator[ToolCallHandle]:
        """``arguments`` are the model's arguments without the customer_id (the gateway injects that afterwards)."""
        arguments_text = self.text(_json(arguments), scope)
        attrs = {
            **self._scope_attrs(scope),
            "bank.agent": agent,
            "mcp.server": server,
            "mcp.tool.name": tool,
            "gen_ai.tool.name": tool,
            "bank.tool.arguments": arguments_text,
            "langfuse.observation.type": "tool",
            "langfuse.observation.input": arguments_text,
        }
        started = time.perf_counter()
        outcome = "error"
        with self._span(f"tool.call {tool}", "tool_call", attrs) as span:
            handle = ToolCallHandle(span)
            try:
                yield handle
                outcome = "ok" if handle.ok else "error"
            finally:
                self.metrics.tool_calls.labels(agent, tool, outcome).inc()
                self.metrics.tool_duration.labels(agent, tool).observe(time.perf_counter() - started)

    def llm_call(self, scope: ScopeLike, agent: str, model: str, *, provider: str) -> LlmCall:
        """Use as ``with telemetry.llm_call(...) as call`` or ``call.finish()`` / ``call.fail()`` explicitly."""
        return LlmCall(self, scope, agent, model, provider)

    def authorization(self, scope: ScopeLike, agent: str, decision: str, *, ok: bool) -> None:
        outcome = "allowed" if ok else "denied"
        self.metrics.authorization.labels(agent, decision, outcome).inc()
        trace.get_current_span().add_event(
            "authorization", {"bank.agent": agent, "bank.authorization.decision": decision, "bank.authorization.ok": ok}
        )

    # -- usage ---------------------------------------------------------------------------------

    async def _flush_usage(self, turn: _TurnUsage) -> None:
        if self.usage is None or not turn.rows:
            return
        try:
            await self.usage.add(turn.customer_id, turn.session_id, turn.rows)
        except Exception as exc:  # telemetry must never fail a customer's request
            log.warning("Could not store usage: %s", type(exc).__name__)


class ChatRequestHandle:
    def __init__(self, telemetry: Telemetry, scope: ScopeLike, span: Span) -> None:
        self._telemetry, self._scope, self._span = telemetry, scope, span

    def set_answer(self, answer: str) -> None:
        self._span.set_attribute("langfuse.observation.output", self._telemetry.text(answer, self._scope))


class AgentCallHandle:
    def __init__(self, telemetry: Telemetry, scope: ScopeLike, span: Span) -> None:
        self._telemetry, self._scope, self._span = telemetry, scope, span
        self.ok = True

    def finish(self, answer: str, *, ok: bool) -> None:
        self.ok = ok
        self._span.set_attribute("langfuse.observation.output", self._telemetry.text(answer, self._scope))
        if not ok:
            self._span.set_status(Status(StatusCode.ERROR, "sub-agent failed"))


class ToolCallHandle:
    def __init__(self, span: Span) -> None:
        self._span = span
        self.ok = True

    def finish(self, *, ok: bool, error_type: str | None = None) -> None:
        self.ok = ok
        self._span.set_attribute("bank.tool.ok", ok)
        if not ok:
            self._span.set_attribute("error.type", error_type or "tool_error")
            self._span.set_status(Status(StatusCode.ERROR, error_type or "tool_error"))


class LlmCall:
    """One model call: a span plus latency, token, cost and usage accounting."""

    def __init__(self, telemetry: Telemetry, scope: ScopeLike, agent: str, model: str, provider: str) -> None:
        self._t = telemetry
        self._scope = scope
        self._agent = agent
        self._model = model
        self._provider = provider
        self._started = time.perf_counter()
        self._done = False
        self._prompt: str | None = None
        self._span = telemetry.tracer.start_span(
            f"chat {model}",
            attributes={
                **telemetry._scope_attrs(scope),
                "bank.span.kind": "llm_call",
                "bank.agent": agent,
                "gen_ai.operation.name": "chat",
                "gen_ai.system": provider,
                "gen_ai.request.model": model,
                "langfuse.observation.type": "generation",
                "langfuse.observation.model.name": model,
            },
        )

    def set_prompt(self, prompt: Any) -> None:
        """Record what was sent to the model (any JSON-able object or text)."""
        if self._span.is_recording():
            text = prompt if isinstance(prompt, str) else _json(prompt)
            self._prompt = self._t.text(text, self._scope)

    def finish(self, *, input_tokens: int, output_tokens: int, completion: Any = None) -> None:
        if self._done:
            return
        self._done = True
        elapsed = time.perf_counter() - self._started
        t, scope, agent, model = self._t, self._scope, self._agent, self._model
        cost = t.prices.cost(model, input_tokens, output_tokens)
        cost_nano = cost.total_nano_usd if cost else 0
        cost_usd = float(cost.total_usd) if cost else 0.0

        span = self._span
        span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
        span.set_attribute("bank.cost.usd", cost_usd)
        span.set_attribute("bank.cost.priced", cost is not None)
        span.set_attribute("bank.price_table.version", t.prices.version)
        span.set_attribute(
            "langfuse.observation.usage_details", _json({"input": input_tokens, "output": output_tokens})
        )
        if cost is not None:
            span.set_attribute(
                "langfuse.observation.cost_details",
                _json(
                    {
                        "input": float(cost.input_usd),
                        "output": float(cost.output_usd),
                        "total": cost_usd,
                    }
                ),
            )
        if self._prompt is not None:
            span.add_event("gen_ai.content.prompt", {"gen_ai.prompt": self._prompt})
            span.set_attribute("langfuse.observation.input", self._prompt)
        if completion is not None and span.is_recording():
            text = completion if isinstance(completion, str) else _json(completion)
            text = t.text(text, scope)
            span.add_event("gen_ai.content.completion", {"gen_ai.completion": text})
            span.set_attribute("langfuse.observation.output", text)
        span.end()

        m = t.metrics
        m.llm_calls.labels(agent, model, "ok").inc()
        m.llm_duration.labels(agent, model).observe(elapsed)
        m.llm_tokens.labels(agent, model, "input").inc(input_tokens)
        m.llm_tokens.labels(agent, model, "output").inc(output_tokens)
        m.llm_cost.labels(agent, model).inc(cost_usd)
        if cost is None:
            m.llm_unpriced.labels(agent, model).inc()
            log.warning("No price for model %r; add it to model_prices.toml (cost counted as 0).", model)
        turn = _current_turn.get()
        if turn is not None:
            turn.rows.append(UsageRow(agent, model, input_tokens, output_tokens, cost_nano, cost is not None))

    def fail(self, exc: BaseException) -> None:
        if self._done:
            return
        self._done = True
        span = self._span
        _record_error(span, exc)
        span.set_attribute("error.type", type(exc).__name__)
        if self._prompt is not None:
            span.add_event("gen_ai.content.prompt", {"gen_ai.prompt": self._prompt})
        span.end()
        m = self._t.metrics
        m.llm_calls.labels(self._agent, self._model, "error").inc()
        m.llm_duration.labels(self._agent, self._model).observe(time.perf_counter() - self._started)

    def __enter__(self) -> LlmCall:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if exc is not None:
            self.fail(exc)
        elif not self._done:
            self.finish(input_tokens=0, output_tokens=0)


NULL_TELEMETRY = Telemetry()
"""Used when no telemetry is wired in: no-op spans, a private registry that is never exposed."""
