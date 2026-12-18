"""Optional live check against the real Anthropic and OpenAI APIs.

Skipped unless both ANTHROPIC_API_KEY and OPENAI_API_KEY are set. It uses the real
coordinator and sub-agent models but the in-process MCP servers on the test database,
so it needs no running stack. It spends a few cents; run it with ``make test-live``.
"""

from __future__ import annotations

import os

import anthropic
import pytest
from bank_backend.authorization import ACCOUNTS
from bank_backend.chat import ChatService
from bank_backend.config import Settings
from bank_backend.coordinator import Coordinator
from bank_backend.hooks import NoopHooks
from bank_backend.session_store import SessionStore
from bank_backend.subagents import SubagentRunner

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        not (os.environ.get("ANTHROPIC_API_KEY") and os.environ.get("OPENAI_API_KEY")),
        reason="needs ANTHROPIC_API_KEY and OPENAI_API_KEY",
    ),
]


async def test_live_balance_question_goes_through_claude_and_the_accounts_agent(mcp_gateways, redis) -> None:
    settings = Settings.from_env()
    hooks = NoopHooks()
    runner = SubagentRunner(mcp_gateways, model_for=lambda _: settings.subagent_model, hooks=hooks)
    coordinator = Coordinator(anthropic.AsyncAnthropic(), runner, settings, hooks)
    chat = ChatService(SessionStore(redis, ttl_seconds=300), coordinator, hooks)

    result = await chat.chat("cust_001", "live-smoke-session", "What accounts do I have and what are their balances?")

    assert result.answer.strip()
    assert ACCOUNTS in {call.agent for call in result.agent_calls}
    assert all(t.ok for call in result.agent_calls for t in call.tools)
