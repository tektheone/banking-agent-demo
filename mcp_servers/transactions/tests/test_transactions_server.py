from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from bank_mcp_transactions import create_server

pytestmark = pytest.mark.anyio


@pytest.fixture
async def tools(connect):
    async with connect(create_server) as caller:
        yield caller


def customer_txn_ids(admin_query, customer_id: str) -> set[str]:
    rows = admin_query(
        "SELECT t.transaction_id FROM transactions t JOIN accounts a USING (account_id) WHERE a.customer_id = %s",
        (customer_id,),
    )
    return {r["transaction_id"] for r in rows}


async def test_exposes_the_three_read_only_tools(tools) -> None:
    listed = await tools.client.list_tools()
    assert {t.name for t in listed.tools} == {"list_transactions", "search_transactions", "get_spending_summary"}
    for tool in listed.tools:
        assert "customer_id" in tool.input_schema["required"]
        assert tool.annotations is not None and tool.annotations.read_only_hint is True


async def test_list_transactions_returns_only_that_customers_transactions(tools, admin_query) -> None:
    result = await tools.ok("list_transactions", customer_id="cust_002", limit=200)
    ids = {t["transaction_id"] for t in result["transactions"]}
    assert ids == customer_txn_ids(admin_query, "cust_002")
    assert result["count"] == len(ids) == 50
    posted = [t["posted_at"] for t in result["transactions"]]
    assert posted == sorted(posted, reverse=True)


async def test_list_transactions_default_limit_and_limit(tools) -> None:
    assert (await tools.ok("list_transactions", customer_id="cust_001"))["count"] == 50
    assert (await tools.ok("list_transactions", customer_id="cust_001", limit=5))["count"] == 5
    await tools.error("list_transactions", customer_id="cust_001", limit=0)
    await tools.error("list_transactions", customer_id="cust_001", limit=500)


async def test_list_transactions_filters_by_category_and_account(tools) -> None:
    result = await tools.ok("list_transactions", customer_id="cust_001", category="Income", limit=200)
    assert result["count"] > 0
    assert {t["category"] for t in result["transactions"]} == {"income"}
    assert {t["account_id"] for t in result["transactions"]} == {"acc_001_chk"}

    savings = await tools.ok("list_transactions", customer_id="cust_001", account_id="acc_001_sav", limit=200)
    assert savings["count"] > 0
    assert {t["account_id"] for t in savings["transactions"]} == {"acc_001_sav"}


async def test_list_transactions_filters_by_inclusive_date_range(tools, admin_query) -> None:
    today = date.today()
    start, end = today - timedelta(days=30), today - timedelta(days=10)
    result = await tools.ok(
        "list_transactions", customer_id="cust_005", start_date=start.isoformat(), end_date=end.isoformat(), limit=200
    )
    expected = admin_query(
        """
        SELECT count(*) AS n FROM transactions t JOIN accounts a USING (account_id)
        WHERE a.customer_id = 'cust_005' AND t.posted_at::date BETWEEN %s AND %s
        """,
        (start, end),
    )[0]["n"]
    assert result["count"] == expected > 0
    for txn in result["transactions"]:
        assert start <= date.fromisoformat(txn["posted_at"][:10]) <= end


async def test_list_transactions_rejects_inverted_date_range(tools) -> None:
    message = await tools.error(
        "list_transactions", customer_id="cust_001", start_date="2026-02-01", end_date="2026-01-01"
    )
    assert "start_date" in message


async def test_search_transactions_matches_merchant_and_description(tools) -> None:
    result = await tools.ok("search_transactions", customer_id="cust_001", query="payroll")
    assert result["count"] > 0
    assert all("payroll" in (t["merchant"] + t["description"]).lower() for t in result["transactions"])

    quickpay = await tools.ok("search_transactions", customer_id="cust_001", query="dinner split")
    assert quickpay["count"] == 1


async def test_search_transactions_treats_wildcards_literally(tools) -> None:
    result = await tools.ok("search_transactions", customer_id="cust_001", query="%%")
    assert result["count"] == 0


async def test_search_never_returns_other_customers_transactions(tools, admin_query) -> None:
    # Every customer has Acme Corp payroll deposits; cust_003 must only see their own.
    result = await tools.ok("search_transactions", customer_id="cust_003", query="Acme", limit=100)
    assert result["count"] > 0
    assert {t["transaction_id"] for t in result["transactions"]} <= customer_txn_ids(admin_query, "cust_003")


async def test_spending_summary_by_category_matches_database(tools, admin_query) -> None:
    # Oracle from the tool's contract: all money out counts as spending except moves between the customer's
    # own accounts (own-account transfers and card payments, whose descriptions name the other own account).
    rows = admin_query(
        """
        SELECT t.category, -sum(t.amount) AS spent FROM transactions t JOIN accounts a USING (account_id)
        WHERE a.customer_id = 'cust_001' AND t.amount < 0
          AND NOT EXISTS (
              SELECT 1 FROM accounts own
              WHERE own.customer_id = a.customer_id AND own.account_id <> t.account_id
                AND t.description LIKE '%%' || own.account_id || '%%'
          )
        GROUP BY t.category
        """
    )
    expected = {r["category"]: r["spent"] for r in rows}
    result = await tools.ok("get_spending_summary", customer_id="cust_001", group_by="category")
    got = {g["key"]: Decimal(g["total_spent"]) for g in result["groups"]}
    assert got == expected
    assert Decimal(result["total_spent"]) == sum(expected.values())
    totals = [Decimal(g["total_spent"]) for g in result["groups"]]
    assert totals == sorted(totals, reverse=True)

    # A QuickPay payment to another person is money leaving the customer, so it must count as spending.
    sent = await tools.ok("search_transactions", customer_id="cust_001", query="QuickPay to")
    assert sent["count"] == 1
    payment = sent["transactions"][0]
    assert Decimal(payment["amount"]) < 0
    assert got.get(payment["category"], Decimal(0)) >= -Decimal(payment["amount"])


async def test_spending_summary_by_month(tools) -> None:
    result = await tools.ok("get_spending_summary", customer_id="cust_004", group_by="month")
    keys = [g["key"] for g in result["groups"]]
    assert keys == sorted(keys)
    assert 3 <= len(keys) <= 4  # 90 days spans three or four calendar months
    assert sum(Decimal(g["total_spent"]) for g in result["groups"]) == Decimal(result["total_spent"])


async def test_spending_summary_with_no_matches_is_zero(tools) -> None:
    result = await tools.ok(
        "get_spending_summary", customer_id="cust_001", start_date="2000-01-01", end_date="2000-01-31"
    )
    assert result["groups"] == []
    assert Decimal(result["total_spent"]) == 0
    assert result["transaction_count"] == 0


@pytest.mark.parametrize(
    ("tool", "extra"),
    [
        ("list_transactions", {}),
        ("search_transactions", {"query": "payroll"}),
        ("get_spending_summary", {}),
    ],
)
async def test_cannot_filter_by_another_customers_account(tools, tool, extra) -> None:
    message = await tools.error(tool, customer_id="cust_002", account_id="acc_001_chk", **extra)
    assert "not found for this customer" in message


@pytest.mark.parametrize("tool", ["list_transactions", "get_spending_summary"])
async def test_unknown_customer_is_an_error(tools, tool) -> None:
    assert "Unknown customer_id" in await tools.error(tool, customer_id="cust_999")
