"""Accounts MCP server: read-only views of a customer's accounts and balances."""

from __future__ import annotations

from typing import Annotated, Any

from bank_mcp_common import READ_ONLY, CustomerId, Database, require_customer
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

AccountId = Annotated[str, Field(description="Account ID from list_accounts, e.g. 'acc_001_chk'.", max_length=64)]

INSTRUCTIONS = (
    "Read-only access to one customer's bank accounts. Every tool needs the authenticated customer_id and only "
    "returns that customer's data. Amounts are decimal strings in the account currency. For credit cards, "
    "current_balance is the amount owed and available_balance is the remaining credit."
)


async def _account_or_error(db: Database, customer_id: str, account_id: str, columns: str) -> dict[str, Any]:
    await require_customer(db, customer_id)
    row = await db.fetch_one(
        f"SELECT {columns} FROM accounts WHERE customer_id = %s AND account_id = %s",
        (customer_id, account_id),
    )
    if row is None:
        # Same message whether the account is missing or belongs to someone else.
        raise ToolError(f"Account {account_id!r} not found for this customer.")
    return row


def create_server(db: Database) -> MCPServer:
    server = MCPServer("bank-accounts", instructions=INSTRUCTIONS, version="0.1.0")

    @server.tool(annotations=READ_ONLY)
    async def list_accounts(customer_id: CustomerId) -> dict[str, Any]:
        """List the customer's accounts with type, nickname, status and current balance."""
        await require_customer(db, customer_id)
        accounts = await db.fetch_all(
            """
            SELECT account_id, account_type, nickname, right(account_number, 4) AS account_number_last4,
                   currency, current_balance, available_balance, status
            FROM accounts
            WHERE customer_id = %s
            ORDER BY opened_on, account_id
            """,
            (customer_id,),
        )
        return {"customer_id": customer_id, "accounts": accounts}

    @server.tool(annotations=READ_ONLY)
    async def get_account_balance(customer_id: CustomerId, account_id: AccountId) -> dict[str, Any]:
        """Get the current and available balance of one of the customer's accounts."""
        row = await _account_or_error(
            db,
            customer_id,
            account_id,
            "account_id, account_type, currency, current_balance, available_balance, credit_limit, now() AS as_of",
        )
        return row

    @server.tool(annotations=READ_ONLY)
    async def get_account_details(customer_id: CustomerId, account_id: AccountId) -> dict[str, Any]:
        """Get full details of one of the customer's accounts, including account number, rate and status."""
        return await _account_or_error(
            db,
            customer_id,
            account_id,
            "account_id, customer_id, account_type, nickname, account_number, routing_number, currency, "
            "current_balance, available_balance, credit_limit, interest_rate, status, opened_on",
        )

    return server
