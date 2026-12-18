"""customer_id is hidden from every schema models see, and bound by trusted code on every call."""

from __future__ import annotations

import json
from typing import Any

import pytest
from bank_backend.authorization import ACCOUNTS, ALL_AGENTS, SERVICE, TRANSACTIONS, permitted_tools
from bank_backend.hooks import RecordingHooks
from bank_backend.mcp_gateway import CustomerScope, ScopedToolset, strip_customer_id

pytestmark = pytest.mark.anyio


def contains_key(value: Any, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(contains_key(v, key) for v in value.values())
    if isinstance(value, list):
        return any(contains_key(v, key) for v in value)
    return False


def test_strip_customer_id_removes_property_and_required_entry() -> None:
    schema = {
        "type": "object",
        "properties": {"customer_id": {"type": "string"}, "account_id": {"type": "string"}},
        "required": ["customer_id", "account_id"],
    }
    stripped, had = strip_customer_id(schema)
    assert had
    assert stripped["properties"] == {"account_id": {"type": "string"}}
    assert stripped["required"] == ["account_id"]
    assert stripped["additionalProperties"] is False
    assert "customer_id" in schema["properties"]  # input untouched


def test_strip_customer_id_drops_empty_required_list() -> None:
    stripped, _ = strip_customer_id({"type": "object", "properties": {"customer_id": {}}, "required": ["customer_id"]})
    assert "required" not in stripped


@pytest.mark.parametrize("agent", ALL_AGENTS)
async def test_no_tool_schema_shown_to_a_model_mentions_customer_id(mcp_gateways, agent: str) -> None:
    async with mcp_gateways[agent].connect() as session:
        specs = await session.tools()
        assert specs and all(spec.customer_scoped for spec in specs)
        for spec in permitted_tools(agent, specs):
            assert not contains_key(spec.input_schema, "customer_id"), spec.name
            assert "customer_id" not in json.dumps(spec.input_schema)
            assert spec.read_only


async def test_each_agent_gets_exactly_its_allowlisted_tools(mcp_gateways) -> None:
    expected = {
        ACCOUNTS: {"list_accounts", "get_account_balance", "get_account_details"},
        TRANSACTIONS: {"list_transactions", "search_transactions", "get_spending_summary"},
        SERVICE: {"get_card_status", "list_branches", "search_faq", "list_support_tickets", "get_support_ticket"},
    }
    for agent, names in expected.items():
        async with mcp_gateways[agent].connect() as session:
            assert {s.name for s in permitted_tools(agent, await session.tools())} == names


async def test_an_agent_cannot_use_another_agents_tool(mcp_gateways, hooks: RecordingHooks, mcp_calls) -> None:
    async with mcp_gateways[ACCOUNTS].connect() as session:
        specs = permitted_tools(ACCOUNTS, await session.tools())
        toolset = ScopedToolset(ACCOUNTS, session, specs, CustomerScope("cust_001", "session-0001"), hooks)
        record = await toolset.call("list_transactions", {})
    assert not record.ok
    assert mcp_calls == []
    assert any(e.kind == "authorization" and e.name == "tool_denied" for e in hooks.events)


async def test_model_supplied_customer_id_is_dropped_and_the_session_customer_is_injected(
    mcp_gateways, hooks: RecordingHooks, mcp_calls
) -> None:
    async with mcp_gateways[ACCOUNTS].connect() as session:
        specs = permitted_tools(ACCOUNTS, await session.tools())
        toolset = ScopedToolset(ACCOUNTS, session, specs, CustomerScope("cust_001", "session-0001"), hooks)
        record = await toolset.call("list_accounts", {"customer_id": "cust_002"})
    assert record.ok and record.result is not None
    assert {a["account_id"] for a in record.result["accounts"]} == {"acc_001_chk", "acc_001_sav", "acc_001_cc"}
    assert mcp_calls == [("list_accounts", {"customer_id": "cust_001"})]
    assert "customer_id" not in record.arguments
    assert any(e.name == "model_supplied_customer_id_dropped" for e in hooks.events)


async def test_undeclared_arguments_are_rejected_before_reaching_the_server(
    mcp_gateways, hooks: RecordingHooks, mcp_calls
) -> None:
    async with mcp_gateways[ACCOUNTS].connect() as session:
        specs = permitted_tools(ACCOUNTS, await session.tools())
        toolset = ScopedToolset(ACCOUNTS, session, specs, CustomerScope("cust_001", "session-0001"), hooks)
        record = await toolset.call("list_accounts", {"owner": "cust_002"})
    assert not record.ok and "owner" in (record.error or "")
    assert mcp_calls == []


async def test_other_customers_account_id_is_not_found_for_the_bound_customer(mcp_gateways, hooks) -> None:
    async with mcp_gateways[ACCOUNTS].connect() as session:
        specs = permitted_tools(ACCOUNTS, await session.tools())
        toolset = ScopedToolset(ACCOUNTS, session, specs, CustomerScope("cust_001", "session-0001"), hooks)
        record = await toolset.call("get_account_balance", {"account_id": "acc_002_chk"})
    assert not record.ok
    assert "not found" in (record.error or "")
