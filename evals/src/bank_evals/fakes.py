"""Scripted stand-ins for Claude and the OpenAI sub-agent models, and recorders that wrap either kind.

Offline, ``ScriptedClaude`` and ``ScenarioModel`` play the moves written in a scenario's ``script``. Their answers
are *templates* filled in from what the real MCP tools returned (``{{ result.current_balance }}``), so a wrong
number from a tool, or a number mangled by redaction, reaches the final answer and is caught by the checks.

Live, the real clients are used instead. In both modes ``RecordingClaude`` and ``RecordingModel`` wrap the client
and keep every request, which is what the PII and authorisation checks inspect ("what did a model receive?").
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from agents.items import ModelResponse, TResponseInputItem, TResponseStreamEvent
from agents.model_settings import ModelSettings
from agents.models.interface import Model, ModelTracing
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.usage import Usage
from anthropic.types import Message
from bank_backend.coordinator import DELEGATION_TOOLS
from bank_backend.subagents import AGENT_LABELS

from bank_evals.scenario import CoordinatorStep, SubagentStep

# Token counts the fakes report, so every call has a non-zero, predictable cost.
CLAUDE_USAGE = (150, 60)
SUBAGENT_USAGE = Usage(requests=1, input_tokens=90, output_tokens=30, total_tokens=120)

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.\-\[\]=]+)\s*\}\}")
_SELECTOR = re.compile(r"\[([A-Za-z0-9_]+)=([^\]]+)\]")
_LABEL_TO_AGENT = {label: agent for agent, label in AGENT_LABELS.items()}


class ScriptError(AssertionError):
    """The scripted fake was used in a way the scenario did not describe (script exhausted, bad template, ...)."""


def lookup(context: Mapping[str, Any], path: str) -> Any:
    """Resolve ``a.b.0.c`` against nested dicts and lists; ``[key=value]`` picks the list item whose key is value."""
    node: Any = context
    for part in path.split("."):
        try:
            selector = _SELECTOR.fullmatch(part)
            if selector and isinstance(node, list):
                key, wanted = selector.groups()
                node = next(item for item in node if isinstance(item, dict) and str(item.get(key)) == wanted)
            else:
                node = node[int(part)] if isinstance(node, list) else node[part]
        except (KeyError, IndexError, ValueError, TypeError, StopIteration):
            raise ScriptError(f"template field {path!r} is not available (stopped at {part!r})") from None
    return node


def render(text: str, context: Mapping[str, Any]) -> str:
    """Fill ``{{ path }}`` fields in ``text`` from ``context``."""
    return _PLACEHOLDER.sub(lambda m: str(lookup(context, m.group(1))), text)


# -- Claude ------------------------------------------------------------------------------------------


def _message(blocks: list[dict[str, Any]], stop_reason: str) -> Message:
    return Message.model_validate(
        {
            "id": "msg_eval",
            "type": "message",
            "role": "assistant",
            "model": "claude-scripted",
            "content": blocks,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": CLAUDE_USAGE[0], "output_tokens": CLAUDE_USAGE[1]},
        }
    )


def _tool_answers(request: Mapping[str, Any]) -> dict[str, str]:
    """What each sub-agent told Claude in the latest tool results: ``{agent: text}``."""
    messages = request.get("messages") or []
    last = messages[-1] if messages else {}
    content = last.get("content")
    answers: dict[str, str] = {}
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            text = str(block.get("content", ""))
            match = re.match(r"\[([^\]]+)\]\s*(.*)", text, re.S)
            if match and match.group(1) in _LABEL_TO_AGENT:
                answers[_LABEL_TO_AGENT[match.group(1)]] = match.group(2)
    return answers


class ScriptedClaude:
    """``AsyncAnthropic`` stand-in that plays the coordinator steps of a scenario, one per ``messages.create``."""

    def __init__(self, facts: Mapping[str, Any]) -> None:
        self._facts = dict(facts)
        self._steps: list[CoordinatorStep] = []
        self._counter = 0
        self.errors: list[str] = []  # script mistakes (bad template, exhausted script), reported by the checks
        self.messages = SimpleNamespace(create=self._create)

    def extend(self, steps: list[CoordinatorStep]) -> None:
        self._steps.extend(steps)

    @property
    def remaining(self) -> int:
        return len(self._steps)

    async def _create(self, **request: Any) -> Message:
        try:
            return self._respond(request)
        except ScriptError as exc:
            self.errors.append(f"scripted coordinator: {exc}")
            raise

    def _respond(self, request: Mapping[str, Any]) -> Message:
        if not self._steps:
            raise ScriptError("the scripted coordinator was called more often than its script describes")
        step = self._steps.pop(0)
        answers = _tool_answers(request)
        context = {"facts": self._facts, "answers": answers, "answer": next(iter(answers.values()), "")}
        if step.say is not None:
            return _message([{"type": "text", "text": render(step.say, context)}], "end_turn")
        blocks: list[dict[str, Any]] = []
        for delegation in step.delegate or []:
            self._counter += 1
            blocks.append(
                {
                    "type": "tool_use",
                    "id": f"toolu_eval_{self._counter}",
                    "name": DELEGATION_TOOLS[delegation.agent]["name"],
                    "input": {"request": render(delegation.request, context)},
                }
            )
        for raw in step.tool_use or []:
            self._counter += 1
            blocks.append(
                {"type": "tool_use", "id": f"toolu_eval_{self._counter}", "name": raw.tool, "input": raw.input}
            )
        return _message(blocks, "tool_use")


class RecordingClaude:
    """Wraps any client with ``messages.create`` and keeps a deep copy of every request."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.requests: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **request: Any) -> Any:
        self.requests.append(copy.deepcopy(request))
        return await self._inner.messages.create(**request)


# -- OpenAI sub-agents -------------------------------------------------------------------------------


def _item(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def latest_tool_results(model_input: Any) -> list[Any]:
    """The tool outputs of the most recent round of calls in a sub-agent's input, parsed from JSON where possible."""
    outputs: list[Any] = []
    for item in reversed(model_input if isinstance(model_input, list) else []):
        if _item(item, "type") == "function_call_output":
            raw = _item(item, "output")
            try:
                outputs.append(json.loads(raw))
            except (TypeError, ValueError):
                outputs.append({"error": str(raw)})
        elif outputs:
            break
    outputs.reverse()
    return outputs


class ScenarioModel(ScriptedModel):
    """A scripted OpenAI sub-agent model whose messages are templates over the tool results it was just given."""

    def __init__(self, facts: Mapping[str, Any]) -> None:
        super().__init__(default_usage=SUBAGENT_USAGE)
        self._facts = dict(facts)
        self._call_ids = 0  # the Agents SDK rejects a reused tool call id, so they count up across the whole run
        self.errors: list[str] = []  # script mistakes (bad template), reported by the checks

    def extend_script(self, steps: list[SubagentStep]) -> None:
        for step in steps:
            self.enqueue(ModelStep.respond(self._responder(step)))

    def _responder(self, step: SubagentStep) -> Callable[[Any], Any]:
        def respond(call: Any) -> Any:
            results = latest_tool_results(call.input)
            context = {"facts": self._facts, "results": results, "result": results[0] if results else {}}
            if step.fail is not None:
                return RuntimeError(step.fail)
            if step.say is not None:
                try:
                    return [assistant_message(render(step.say, context))]
                except ScriptError as exc:
                    self.errors.append(f"scripted sub-agent: {exc}")
                    raise
            calls = []
            for tool in step.call or []:
                self._call_ids += 1
                calls.append(function_call(tool.tool, tool.args, call_id=f"call_eval_{self._call_ids}"))
            return calls

        return respond


@dataclass
class ModelRequest:
    """One request a sub-agent's model received."""

    agent: str
    system: str | None
    input: Any
    tools: list[dict[str, Any]] = field(default_factory=list)  # {"name", "parameters"} as offered


class RecordingModel(Model):
    """Wraps an Agents SDK model, keeping what it was sent. Subclass it per model name (see ``recording_model``)."""

    def __init__(self, inner: Model, agent: str, sink: list[ModelRequest]) -> None:
        self._inner = inner
        self._agent = agent
        self._sink = sink

    def _record(self, system: str | None, model_input: Any, tools: list[Any]) -> None:
        offered = [
            {"name": getattr(t, "name", ""), "parameters": copy.deepcopy(getattr(t, "params_json_schema", {}))}
            for t in tools
        ]
        self._sink.append(ModelRequest(self._agent, system, copy.deepcopy(model_input), offered))

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Any],
        output_schema: Any,
        handoffs: list[Any],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: Any,
    ) -> ModelResponse:
        self._record(system_instructions, input, tools)
        return await self._inner.get_response(
            system_instructions,
            input,
            model_settings,
            tools,
            output_schema,
            handoffs,
            tracing,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            prompt=prompt,
        )

    async def stream_response(  # type: ignore[override]
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Any],
        output_schema: Any,
        handoffs: list[Any],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: Any,
    ) -> AsyncIterator[TResponseStreamEvent]:
        self._record(system_instructions, input, tools)
        async for event in self._inner.stream_response(
            system_instructions,
            input,
            model_settings,
            tools,
            output_schema,
            handoffs,
            tracing,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            prompt=prompt,
        ):
            yield event

    def get_retry_advice(self, request: Any) -> Any:
        return self._inner.get_retry_advice(request)

    async def close(self) -> None:
        await self._inner.close()


def recording_model(name: str, inner: Model, agent: str, sink: list[ModelRequest]) -> RecordingModel:
    """A ``RecordingModel`` whose class is called ``name``.

    The sub-agent runner reports ``type(model).__name__`` as the model id on spans and in the cost tracker, so the
    wrapper must carry the id of the model it wraps (``gpt-5.1-codex`` live, a priced stand-in offline).
    """
    return type(name, (RecordingModel,), {})(inner, agent, sink)
