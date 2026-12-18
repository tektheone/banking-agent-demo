"""``ChatHooks`` implementation that plugs PII redaction into the seams in ``bank_backend.hooks``."""

from __future__ import annotations

from bank_backend.hooks import AgentEvent, ChatHooks, NoopHooks, TextStage
from bank_backend.pii.redaction import Redaction


class RedactingHooks:
    """Redacts everything on its way to a model or into storage; restores values for tool calls and the customer.

    ``record`` is passed to ``inner`` untouched, so a tracer or cost tracker can sit behind this object. Tracers
    should still mask free text with ``redact_for_telemetry`` before exporting it.
    """

    def __init__(self, redaction: Redaction, inner: ChatHooks | None = None) -> None:
        self.redaction = redaction
        self.inner = inner or NoopHooks()

    def filter_text(self, text: str, *, stage: TextStage, agent: str) -> str:
        if stage == "tool_input":
            # Placeholders a model wrote into a tool argument become the real value the MCP server needs.
            return self.redaction.restore(text)
        if stage == "customer_view":
            return self.redaction.restore(text) if self.redaction.restore_on_return else text
        return self.redaction.redact(text)

    def record(self, event: AgentEvent) -> None:
        self.inner.record(event)
