"""The seam where PII redaction and tracing/cost tracking plug in (later phases).

Every agent in a chat turn sends text to a model and records what it did through
one ``ChatHooks`` object:

- ``filter_text`` sees each piece of text on its way into or out of a model or the
  user. The PII redactor (``bank_backend.pii``) implements it; the no-op default returns the text unchanged.
  ``tool_input`` and ``customer_view`` run the other way: they put real values back where a model's
  placeholders must not stay (tool arguments, the answer shown to the customer).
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
    "final_answer",  # the answer about to be stored in history (and, normally, returned to the customer)
    "tool_input",  # a tool argument a model wrote, about to go to an MCP server (restore real values)
    "customer_view",  # the stored answer, about to be shown to the authenticated customer (restore real values)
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
