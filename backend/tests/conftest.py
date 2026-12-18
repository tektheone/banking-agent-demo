"""Fixtures for the backend tests: everything runs offline.

Claude is replaced by ``FakeAnthropic`` (scripted responses), the OpenAI sub-agent
models by the Agents SDK's ``ScriptedModel``, Redis by fakeredis, and the MCP
servers are the real ones running in-process against the embedded test Postgres.
"""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from agents.testing import ScriptedModel
from anthropic.types import Message
from bank_backend.auth import issue_token
from bank_backend.authorization import ACCOUNTS, SERVICE, TRANSACTIONS
from bank_backend.chat import ChatService
from bank_backend.config import Settings
from bank_backend.coordinator import Coordinator
from bank_backend.hooks import RecordingHooks
from bank_backend.mcp_gateway import GatewaySession, McpToolGateway
from bank_backend.session_store import SessionStore
from bank_backend.subagents import SubagentRunner
from bank_mcp_accounts import create_server as create_accounts_server
from bank_mcp_service import create_server as create_service_server
from bank_mcp_transactions import create_server as create_transactions_server
from fakeredis import FakeAsyncRedis


def anthropic_message(*blocks: dict[str, Any], stop_reason: str = "end_turn") -> Message:
    return Message.model_validate(
        {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-test",
            "content": list(blocks),
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    )


def text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def tool_use_block(tool_use_id: str, name: str, **input_: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": tool_use_id, "name": name, "input": input_}


def delegation(*blocks: dict[str, Any]) -> Message:
    return anthropic_message(*blocks, stop_reason="tool_use")


class FakeAnthropic:
    """Stands in for ``AsyncAnthropic``: returns scripted ``Message`` objects and records each request."""

    def __init__(self, script: list[Message | Callable[[dict[str, Any]], Message]]) -> None:
        self._script = list(script)
        self.requests: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs: Any) -> Message:
        self.requests.append(copy.deepcopy(kwargs))
        assert self._script, "FakeAnthropic was called more times than scripted"
        step = self._script.pop(0)
        return step(kwargs) if callable(step) else step

    @property
    def exhausted(self) -> bool:
        return not self._script


@pytest.fixture
def make_anthropic() -> Callable[..., FakeAnthropic]:
    return lambda *script: FakeAnthropic(list(script))


@pytest.fixture
def settings() -> Settings:
    return Settings(jwt_secret="test-secret-test-secret-test-secret", coordinator_max_steps=4)


@pytest.fixture
def hooks() -> RecordingHooks:
    return RecordingHooks()


@pytest.fixture
async def redis() -> AsyncIterator[FakeAsyncRedis]:
    client = FakeAsyncRedis()
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def mcp_gateways(db) -> dict[str, McpToolGateway]:
    return {
        ACCOUNTS: McpToolGateway(ACCOUNTS, create_accounts_server(db)),
        TRANSACTIONS: McpToolGateway(TRANSACTIONS, create_transactions_server(db)),
        SERVICE: McpToolGateway(SERVICE, create_service_server(db)),
    }


@pytest.fixture
def mcp_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Every (tool, arguments) pair that actually reaches an MCP server."""
    calls: list[tuple[str, dict[str, Any]]] = []
    original = GatewaySession.call_raw

    async def spy(self: GatewaySession, name: str, arguments: dict[str, Any]) -> Any:
        calls.append((name, dict(arguments)))
        return await original(self, name, arguments)

    monkeypatch.setattr(GatewaySession, "call_raw", spy)
    return calls


@pytest.fixture
def make_chat_service(
    settings: Settings, redis: FakeAsyncRedis, mcp_gateways: dict[str, McpToolGateway], hooks: RecordingHooks
) -> Callable[..., ChatService]:
    """``make_chat_service(fake_anthropic, accounts=ScriptedModel(...), ...)`` wires the whole backend."""

    def build(anthropic_client: FakeAnthropic, **subagent_models: ScriptedModel) -> ChatService:
        runner = SubagentRunner(
            mcp_gateways,
            model_for=lambda agent: subagent_models[agent],
            hooks=hooks,
            max_turns=settings.subagent_max_turns,
        )
        store = SessionStore(
            redis, ttl_seconds=settings.session_ttl_seconds, max_messages=settings.history_max_messages
        )
        return ChatService(store, Coordinator(anthropic_client, runner, settings, hooks), hooks)

    return build


@pytest.fixture
def token_for(settings: Settings) -> Callable[[str], str]:
    return lambda customer_id: issue_token(settings, customer_id)


@pytest.fixture
def claude() -> SimpleNamespace:
    """Builders for scripted Claude responses."""
    return SimpleNamespace(
        text=text_block,
        tool_use=tool_use_block,
        final=lambda text: anthropic_message(text_block(text)),
        call=delegation,
        message=anthropic_message,
    )
