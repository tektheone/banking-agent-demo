"""LLM-call spans for the OpenAI Agents SDK sub-agents, via the SDK's own run hooks."""

from __future__ import annotations

from typing import Any

from agents import RunHooks

from bank_backend.telemetry.core import LlmCall, ScopeLike, Telemetry


def _dump(item: Any) -> Any:
    dump = getattr(item, "model_dump", None)
    return dump(exclude_none=True) if callable(dump) else item


class LlmCallRunHooks(RunHooks):
    """One ``chat <model>`` span (with usage and cost) per model request a sub-agent makes."""

    def __init__(self, telemetry: Telemetry, scope: ScopeLike, agent: str, model: str) -> None:
        self._telemetry = telemetry
        self._scope = scope
        self._agent = agent
        self._model = model
        self._open: LlmCall | None = None

    async def on_llm_start(self, context: Any, agent: Any, system_prompt: str | None, input_items: Any) -> None:
        self._end_open()
        self._open = self._telemetry.llm_call(self._scope, self._agent, self._model, provider="openai")
        self._open.set_prompt({"system": system_prompt, "input": input_items})

    async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
        call, self._open = self._open, None
        if call is not None:
            usage = response.usage
            call.finish(
                input_tokens=int(usage.input_tokens or 0),
                output_tokens=int(usage.output_tokens or 0),
                completion=[_dump(item) for item in response.output],
            )

    def _end_open(self) -> None:
        if self._open is not None:
            self._open.fail(RuntimeError("model call did not complete"))
            self._open = None

    def close(self, error: BaseException | None = None) -> None:
        """End a call still open when the run ended (for example because the model raised)."""
        if self._open is not None:
            self._open.fail(error or RuntimeError("model call did not complete"))
            self._open = None


__all__ = ["LlmCallRunHooks"]
