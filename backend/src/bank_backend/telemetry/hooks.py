"""Chains telemetry onto the phase-2 ``ChatHooks`` seam."""

from __future__ import annotations

from bank_backend.hooks import AgentEvent, ChatHooks, TextStage
from bank_backend.telemetry.core import Telemetry


class _EventScope:
    def __init__(self, event: AgentEvent) -> None:
        self.customer_id = event.customer_id
        self.session_id = event.session_id


class TelemetryHooks:
    """Wraps another ``ChatHooks`` (for example the PII redactor) and counts authorisation decisions.

    Model and tool calls are traced where they happen (see ``Telemetry``), because spans need their
    start and end; authorisation decisions are instantaneous, so they arrive here as events.
    """

    def __init__(self, inner: ChatHooks, telemetry: Telemetry) -> None:
        self._inner = inner
        self._telemetry = telemetry

    def filter_text(self, text: str, *, stage: TextStage, agent: str) -> str:
        return self._inner.filter_text(text, stage=stage, agent=agent)

    def record(self, event: AgentEvent) -> None:
        if event.kind == "authorization":
            self._telemetry.authorization(_EventScope(event), event.agent, event.name, ok=event.ok)
        self._inner.record(event)
