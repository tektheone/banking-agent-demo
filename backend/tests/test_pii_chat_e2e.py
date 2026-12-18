"""PII end to end through ``POST /chat``: scripted Claude, scripted sub-agent models, real MCP servers and seed data.

Whatever the models, the logs, Redis and the hook events receive must contain none of the seeded customers'
personal data; the signed-in customer still gets real values back (unless restore is switched off).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from agents.testing import ScriptedModel, assistant_message, function_call
from bank_backend.auth import issue_token
from bank_backend.authorization import ACCOUNTS, SERVICE, TRANSACTIONS
from bank_backend.chat import ChatService
from bank_backend.config import Settings
from bank_backend.coordinator import Coordinator
from bank_backend.hooks import RecordingHooks
from bank_backend.main import create_app
from bank_backend.mcp_gateway import McpToolGateway
from bank_backend.pii import PlaceholderStore, PresidioDetector, RedactingHooks, Redaction, RegexDetector
from bank_backend.session_store import SessionStore
from bank_backend.subagents import SubagentRunner
from fakeredis import FakeAsyncRedis

pytestmark = pytest.mark.anyio

SESSION = "session-pii-01"
USER_MESSAGE = (
    "My name is Avery Sample, my card is 5555557679850088, my email is avery.sample@example.com and my phone "
    "is +1-202-555-0101. Which cards do I have, and what is my account number?"
)


@pytest.fixture(scope="module")
def presidio() -> PresidioDetector:
    detector = PresidioDetector()
    detector.warm_up()
    return detector


@pytest.fixture(params=["regex", "presidio"])
def detector(request: pytest.FixtureRequest):
    return RegexDetector() if request.param == "regex" else request.getfixturevalue("presidio")


@pytest.fixture
def seed_pii(admin_query) -> list[str]:
    """Every personal value in the seed data: all customers, cards, accounts and branches."""
    values: set[str] = set()
    for table, columns in {
        "customers": ("full_name", "email", "phone", "ssn", "street"),
        "cards": ("card_number", "cardholder_name"),
        "accounts": ("account_number", "routing_number"),
        "branches": ("phone", "street"),
    }.items():
        for row in admin_query(f"SELECT {', '.join(columns)} FROM {table}"):
            values.update(str(v) for v in row.values() if v)
    assert len(values) > 30
    return sorted(values)


def leaked(text: str, values: list[str]) -> list[str]:
    folded = text.casefold()
    return [v for v in values if re.search(rf"(?<![\w.]){re.escape(v.casefold())}(?![\w])", folded)]


@dataclass
class Stack:
    redis: FakeAsyncRedis
    redaction: Redaction
    events: RecordingHooks
    settings: Settings
    claude_requests: list[dict[str, Any]]
    models: list[ScriptedModel]

    def client(self, build: Callable[[], ChatService]) -> httpx.AsyncClient:
        hooks = RedactingHooks(self.redaction, self.events)
        app = create_app(self.settings, hooks=hooks, redaction=self.redaction, chat_service=build())
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def make_stack(detector, mcp_gateways: dict[str, McpToolGateway], settings: Settings):
    redis = FakeAsyncRedis()
    stacks: list[Stack] = []

    def build(restore: bool = True) -> Stack:
        redaction = Redaction(detector, restore_on_return=restore)
        redaction.bind_store(PlaceholderStore(redis, ttl_seconds=settings.session_ttl_seconds))
        stack = Stack(redis, redaction, RecordingHooks(), settings, [], [])
        stacks.append(stack)
        return stack

    yield build


def service_for(
    stack: Stack,
    gateways: dict[str, McpToolGateway],
    make_anthropic,
    script: list[Any],
    **models: ScriptedModel,
) -> ChatService:
    hooks = RedactingHooks(stack.redaction, stack.events)
    anthropic_client = make_anthropic(*script)
    stack.claude_requests = anthropic_client.requests
    stack.models = list(models.values())
    runner = SubagentRunner(
        gateways, model_for=lambda agent: models[agent], hooks=hooks, max_turns=stack.settings.subagent_max_turns
    )
    store = SessionStore(
        stack.redis, ttl_seconds=stack.settings.session_ttl_seconds, max_messages=stack.settings.history_max_messages
    )
    coordinator = Coordinator(anthropic_client, runner, stack.settings, hooks)
    return ChatService(store, coordinator, hooks, turn_scope=stack.redaction.turn)


async def post_chat(client: httpx.AsyncClient, settings: Settings, message: str) -> dict[str, Any]:
    token = issue_token(settings, "cust_001")
    async with client:
        response = await client.post(
            "/chat",
            json={"session_id": SESSION, "message": message},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text
    return response.json()


def first_turn_scripts(claude):
    claude_script = [
        claude.call(claude.tool_use("tu_1", "ask_service_agent", request="Cards and tickets for <PERSON_1>.")),
        claude.call(claude.tool_use("tu_2", "ask_accounts_agent", request="Account details for acc_001_chk.")),
        claude.call(claude.tool_use("tu_3", "ask_transactions_agent", request="Recent activity on acc_001_chk.")),
        claude.final("Hi <PERSON_1>: card <CARD_1> is locked. We have <EMAIL_1> and <PHONE_1> on file."),
    ]
    models = {
        SERVICE: ScriptedModel(
            [
                [
                    function_call("get_card_status", {}, call_id="c1"),
                    function_call("list_branches", {}, call_id="c2"),
                    function_call("get_support_ticket", {"ticket_id": "tkt_1001"}, call_id="c3"),
                    function_call("get_support_ticket", {"ticket_id": "tkt_1002"}, call_id="c4"),
                ],
                [assistant_message("Card <CARD_1> is locked; cardholder <PERSON_1>.")],
            ]
        ),
        ACCOUNTS: ScriptedModel(
            [
                [function_call("get_account_details", {"account_id": "acc_001_chk"}, call_id="c5")],
                [assistant_message("Checking account number and routing number retrieved.")],
            ]
        ),
        TRANSACTIONS: ScriptedModel(
            [
                [function_call("list_transactions", {"account_id": "acc_001_chk", "limit": 60}, call_id="c6")],
                [assistant_message("Listed the transactions.")],
            ]
        ),
    }
    return claude_script, models


async def all_redis_text(redis: FakeAsyncRedis) -> str:
    parts = []
    async for key in redis.scan_iter():
        if key.decode().endswith(":pii"):
            continue  # the vault itself holds the real values by design
        kind = (await redis.type(key)).decode()
        value = await redis.lrange(key, 0, -1) if kind == "list" else [await redis.get(key)]
        parts.extend(v.decode() for v in value if v)
    return "\n".join(parts)


async def test_no_seeded_pii_reaches_models_logs_events_or_storage_and_the_customer_gets_real_values(
    make_stack, mcp_gateways, make_anthropic, claude, settings, seed_pii, caplog
) -> None:
    stack = make_stack()
    claude_script, models = first_turn_scripts(claude)
    service = service_for(stack, mcp_gateways, make_anthropic, claude_script, **models)
    caplog.set_level(logging.DEBUG)

    body = await post_chat(stack.client(lambda: service), settings, USER_MESSAGE)

    # The customer sees the real values...
    assert body["answer"] == (
        "Hi Avery Sample: card 5555557679850088 is locked. "
        "We have avery.sample@example.com and +1-202-555-0101 on file."
    )
    # ...but nothing a model, log, event or store saw contained a seeded value.
    sinks = {
        "claude requests": json.dumps(stack.claude_requests, default=str),
        "subagent models": "\n".join(repr(m.calls) for m in models.values()),
        "hook events": repr(stack.events.events),
        "redis (history, state)": await all_redis_text(stack.redis),
        "logs": caplog.text,
        "api response agents": json.dumps(body["agents"]),
    }
    for name, text in sinks.items():
        assert leaked(text, seed_pii) == [], f"seeded PII leaked into {name}"
    # The redaction really happened where the models looked, not because nothing was passed along.
    assert "<CARD_1>" in sinks["claude requests"] and "<PERSON_1>" in sinks["claude requests"]
    tool_results = repr(models[SERVICE].calls[-1])
    assert "<CARD_2>" in tool_results and "card_001_chk" in tool_results
    assert "<ACCOUNT_" in repr(models[ACCOUNTS].calls[-1]) and "<ROUTING_" in repr(models[ACCOUNTS].calls[-1])
    assert "<EMAIL_" in repr(models[TRANSACTIONS].calls[-1])  # QuickPay counterparty's address, redacted
    stored = await all_redis_text(stack.redis)
    assert "Hi <PERSON_1>: card <CARD_1>" in stored  # history keeps the placeholder form
    assert "Which cards do I have" in stored  # but the question itself is kept


async def test_placeholders_are_stable_across_turns_and_tool_arguments_are_restored(
    make_stack, mcp_gateways, make_anthropic, claude, settings, seed_pii, mcp_calls
) -> None:
    stack = make_stack()
    claude_script, models = first_turn_scripts(claude)
    await post_chat(
        stack.client(lambda: service_for(stack, mcp_gateways, make_anthropic, claude_script, **models)),
        settings,
        USER_MESSAGE,
    )
    vault = json.loads(await stack.redis.get(f"chat:session:{SESSION}:pii"))
    by_value = {value: placeholder for placeholder, _type, value in vault["items"]}
    jordan = by_value["Jordan Placeholder"]
    assert jordan.startswith("<PERSON_")
    assert by_value["5555557679850088"] == "<CARD_1>"
    mcp_calls.clear()

    # Turn two: the name the user types maps to the placeholder the transactions had already produced.
    second_script = [
        claude.call(claude.tool_use("tu_9", "ask_transactions_agent", request=f"Search payments with {jordan}.")),
        claude.final(f"You exchanged QuickPay payments with {jordan}; your card is still <CARD_1>."),
    ]
    second_models = {
        TRANSACTIONS: ScriptedModel(
            [
                [function_call("search_transactions", {"query": jordan}, call_id="c7")],
                [assistant_message(f"Found payments with {jordan}.")],
            ]
        )
    }
    body = await post_chat(
        stack.client(lambda: service_for(stack, mcp_gateways, make_anthropic, second_script, **second_models)),
        settings,
        "Show my payments with Jordan Placeholder",
    )

    first_user_message = stack.claude_requests[0]["messages"][-1]["content"]
    assert first_user_message == f"Show my payments with {jordan}"
    assert (
        body["answer"]
        == "You exchanged QuickPay payments with Jordan Placeholder; your card is still 5555557679850088."
    )
    # The placeholder the model wrote became the real search term at the MCP server, and the tool found rows...
    assert ("search_transactions", {"query": "Jordan Placeholder", "customer_id": "cust_001"}) in mcp_calls
    result_text = repr(second_models[TRANSACTIONS].calls[-1])
    assert "QuickPay" in result_text and "txn_" in result_text
    # ...while the response and the events keep the placeholder.
    assert body["agents"][0]["tools"][0]["arguments"] == {"query": jordan}
    assert leaked(json.dumps(stack.claude_requests, default=str), seed_pii) == []
    # History from turn one came back to Claude in placeholder form.
    history = [m["content"] for m in stack.claude_requests[0]["messages"] if isinstance(m["content"], str)]
    assert any("card <CARD_1> is locked" in text for text in history)


async def test_with_restore_off_the_customer_sees_placeholders(
    make_stack, mcp_gateways, make_anthropic, claude, settings, seed_pii
) -> None:
    stack = make_stack(restore=False)
    claude_script, models = first_turn_scripts(claude)
    body = await post_chat(
        stack.client(lambda: service_for(stack, mcp_gateways, make_anthropic, claude_script, **models)),
        settings,
        USER_MESSAGE,
    )
    assert body["answer"] == "Hi <PERSON_1>: card <CARD_1> is locked. We have <EMAIL_1> and <PHONE_1> on file."
    assert leaked(body["answer"], seed_pii) == []


async def test_pii_in_an_exception_message_does_not_reach_the_logs(
    make_stack, mcp_gateways, make_anthropic, claude, settings, caplog
) -> None:
    stack = make_stack()
    script = [
        claude.call(claude.tool_use("tu_1", "ask_accounts_agent", request="List my accounts.")),
        claude.final("The accounts service is unavailable."),
    ]
    failing = ScriptedModel([RuntimeError("quota exceeded for avery.sample@example.com card 5555557679850088")])
    caplog.set_level(logging.DEBUG)

    await post_chat(
        stack.client(lambda: service_for(stack, mcp_gateways, make_anthropic, script, **{ACCOUNTS: failing})),
        settings,
        "What accounts do I have?",
    )

    assert "sub-agent failed" in caplog.text
    assert "avery.sample@example.com" not in caplog.text and "5555557679850088" not in caplog.text
