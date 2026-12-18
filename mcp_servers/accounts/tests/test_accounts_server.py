from __future__ import annotations

import pytest
from bank_mcp_accounts import create_server

pytestmark = pytest.mark.anyio


@pytest.fixture
async def tools(connect):
    async with connect(create_server) as caller:
        yield caller


async def test_exposes_the_three_read_only_tools(tools) -> None:
    listed = await tools.client.list_tools()
    assert {t.name for t in listed.tools} == {"list_accounts", "get_account_balance", "get_account_details"}
    for tool in listed.tools:
        assert "customer_id" in tool.input_schema["required"]
        assert tool.annotations is not None and tool.annotations.read_only_hint is True


async def test_list_accounts_returns_only_that_customers_accounts(tools, admin_query) -> None:
    result = await tools.ok("list_accounts", customer_id="cust_001")
    expected = {r["account_id"] for r in admin_query("SELECT account_id FROM accounts WHERE customer_id = 'cust_001'")}
    assert {a["account_id"] for a in result["accounts"]} == expected == {"acc_001_chk", "acc_001_sav", "acc_001_cc"}
    checking = next(a for a in result["accounts"] if a["account_type"] == "checking")
    assert len(checking["account_number_last4"]) == 4
    assert "account_number" not in checking


async def test_list_accounts_for_single_account_customer(tools) -> None:
    result = await tools.ok("list_accounts", customer_id="cust_003")
    assert [a["account_id"] for a in result["accounts"]] == ["acc_003_chk"]


async def test_get_account_balance_matches_database(tools, admin_query) -> None:
    result = await tools.ok("get_account_balance", customer_id="cust_001", account_id="acc_001_cc")
    row = admin_query(
        "SELECT current_balance, available_balance, credit_limit FROM accounts WHERE account_id = %s", ("acc_001_cc",)
    )[0]
    assert result["current_balance"] == str(row["current_balance"])
    assert result["available_balance"] == str(row["available_balance"])
    assert result["credit_limit"] == str(row["credit_limit"])
    assert result["as_of"]


async def test_get_account_details_includes_full_account_number(tools, admin_query) -> None:
    result = await tools.ok("get_account_details", customer_id="cust_004", account_id="acc_004_sav")
    row = admin_query("SELECT account_number FROM accounts WHERE account_id = 'acc_004_sav'")[0]
    assert result["account_number"] == row["account_number"]
    assert result["status"] == "frozen"
    assert result["customer_id"] == "cust_004"


@pytest.mark.parametrize("tool", ["get_account_balance", "get_account_details"])
async def test_cannot_read_another_customers_account(tools, tool) -> None:
    message = await tools.error(tool, customer_id="cust_002", account_id="acc_001_chk")
    assert "not found for this customer" in message
    # The refusal must not leak anything about the other customer's account.
    assert "cust_001" not in message


async def test_unknown_account_and_customer_are_errors(tools) -> None:
    assert "not found" in await tools.error("get_account_balance", customer_id="cust_001", account_id="acc_nope")
    assert "Unknown customer_id" in await tools.error("list_accounts", customer_id="cust_999")


async def test_customer_id_is_required(tools) -> None:
    await tools.error("list_accounts")
