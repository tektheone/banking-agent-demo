"""The seam where PII redaction and tracing/cost tracking plug in (later phases).

Every agent in a chat turn sends text to a model and records what it did through
one ``ChatHooks`` object:

- ``filter_text`` sees each piece of text on its way into or out of a model or the
  user. A PII redactor implements it; the default returns the text unchanged.
- ``record`` receives an ``AgentEvent`` for every model call (with token usage),
  tool call and authorisation decision. A tracer or cost tracker implements it;
  the default drops events.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

TextStage = Literal[
    "user_input",  # the customer's message, before any model sees it
    "model_input",  # text a model is about to receive (prompts, delegated requests, tool results)
    "model_output",  # text a model produced
    "final_answer",  # the answer about to be returned to the customer and stored in history
]

EventKind = Literal["model_call", "tool_call", "authorization"]


@dataclass(frozen=True)
class AgentEvent:
    kind: EventKind
    agent: str
    name: str  # model id, tool name or decision name
    session_id: str
    customer_id: str
    input_tokens: int = 0
    output_tokens: int = 0
    ok: bool = True
    detail: dict[str, Any] = field(default_factory=dict)


class ChatHooks(Protocol):
    def filter_text(self, text: str, *, stage: TextStage, agent: str) -> str: ...

    def record(self, event: AgentEvent) -> None: ...


class NoopHooks:
    """Default hooks: no redaction, no telemetry."""

    def filter_text(self, text: str, *, stage: TextStage, agent: str) -> str:
        return text

    def record(self, event: AgentEvent) -> None:
        return None


class RecordingHooks(NoopHooks):
    """Keeps every event in memory; handy in tests and for debugging."""

    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def record(self, event: AgentEvent) -> None:
        self.events.append(event)
