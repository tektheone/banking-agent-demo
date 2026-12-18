"""Transactions MCP server: read-only transaction history, search and spending summaries."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from bank_mcp_common import READ_ONLY, CustomerId, Database, like_pattern, require_customer
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

OptionalAccountId = Annotated[
    str | None, Field(description="Limit to one of the customer's accounts, e.g. 'acc_001_chk'.", max_length=64)
]
StartDate = Annotated[date | None, Field(description="First day to include (YYYY-MM-DD).")]
EndDate = Annotated[date | None, Field(description="Last day to include (YYYY-MM-DD), inclusive.")]

# Moving money between the customer's own accounts is not spending.
NON_SPENDING_CATEGORIES = ("transfer", "card_payment")

TRANSACTION_COLUMNS = (
    "t.transaction_id, t.account_id, t.posted_at, t.amount, t.merchant, t.category, t.description, t.status"
)

INSTRUCTIONS = (
    "Read-only access to one customer's transaction history. Every tool needs the authenticated customer_id and "
    "only returns that customer's transactions. Amounts are signed decimal strings: negative is money out, positive "
    "is money in. Dates are inclusive and in YYYY-MM-DD form."
)


class _Filter:
    """Accumulates WHERE clauses that always start with the customer scope."""

    def __init__(self, customer_id: str) -> None:
        self.clauses = ["a.customer_id = %s"]
        self.params: list[Any] = [customer_id]

    def add(self, clause: str, *params: Any) -> None:
        self.clauses.append(clause)
        self.params.extend(params)

    @property
    def where(self) -> str:
        return " AND ".join(self.clauses)


async def _base_filter(
    db: Database,
    customer_id: str,
    account_id: str | None,
    start_date: date | None,
    end_date: date | None,
) -> _Filter:
    await require_customer(db, customer_id)
    if start_date and end_date and start_date > end_date:
        raise ToolError("start_date must be on or before end_date.")
    flt = _Filter(customer_id)
    if account_id is not None:
        owned = await db.fetch_one(
            "SELECT 1 AS ok FROM accounts WHERE customer_id = %s AND account_id = %s", (customer_id, account_id)
        )
        if owned is None:
            raise ToolError(f"Account {account_id!r} not found for this customer.")
        flt.add("t.account_id = %s", account_id)
    if start_date is not None:
        flt.add("t.posted_at >= %s::date", start_date)
    if end_date is not None:
        flt.add("t.posted_at < %s::date + 1", end_date)
    return flt


def create_server(db: Database) -> MCPServer:
    server = MCPServer("bank-transactions", instructions=INSTRUCTIONS, version="0.1.0")

    @server.tool(annotations=READ_ONLY)
    async def list_transactions(
        customer_id: CustomerId,
        account_id: OptionalAccountId = None,
        start_date: StartDate = None,
        end_date: EndDate = None,
        category: Annotated[
            str | None, Field(description="Category such as 'groceries', 'dining' or 'income'.", max_length=64)
        ] = None,
        limit: Annotated[int, Field(ge=1, le=200, description="Maximum transactions to return.")] = 50,
    ) -> dict[str, Any]:
        """List the customer's transactions, newest first, optionally filtered by account, date range and category."""
        flt = await _base_filter(db, customer_id, account_id, start_date, end_date)
        if category is not None:
            flt.add("lower(t.category) = lower(%s)", category)
        rows = await db.fetch_all(
            f"""
            SELECT {TRANSACTION_COLUMNS}
            FROM transactions t JOIN accounts a ON a.account_id = t.account_id
            WHERE {flt.where}
            ORDER BY t.posted_at DESC, t.transaction_id DESC
            LIMIT %s
            """,
            [*flt.params, limit],
        )
        return {"customer_id": customer_id, "count": len(rows), "transactions": rows}

    @server.tool(annotations=READ_ONLY)
    async def search_transactions(
        customer_id: CustomerId,
        query: Annotated[
            str, Field(min_length=2, max_length=100, description="Text to find in the merchant name or description.")
        ],
        account_id: OptionalAccountId = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Maximum transactions to return.")] = 25,
    ) -> dict[str, Any]:
        """Search the customer's transactions by merchant name or description text (case-insensitive)."""
        flt = await _base_filter(db, customer_id, account_id, None, None)
        pattern = like_pattern(query)
        flt.add("(t.merchant ILIKE %s OR t.description ILIKE %s)", pattern, pattern)
        rows = await db.fetch_all(
            f"""
            SELECT {TRANSACTION_COLUMNS}
            FROM transactions t JOIN accounts a ON a.account_id = t.account_id
            WHERE {flt.where}
            ORDER BY t.posted_at DESC, t.transaction_id DESC
            LIMIT %s
            """,
            [*flt.params, limit],
        )
        return {"customer_id": customer_id, "query": query, "count": len(rows), "transactions": rows}

    @server.tool(annotations=READ_ONLY)
    async def get_spending_summary(
        customer_id: CustomerId,
        group_by: Annotated[
            Literal["category", "month"], Field(description="Group spending by 'category' or calendar 'month'.")
        ] = "category",
        start_date: StartDate = None,
        end_date: EndDate = None,
        account_id: OptionalAccountId = None,
    ) -> dict[str, Any]:
        """Summarise the customer's spending (money out, excluding transfers between their own accounts and card
        payments), grouped by category or by month. Totals are positive decimal strings."""
        flt = await _base_filter(db, customer_id, account_id, start_date, end_date)
        flt.add("t.amount < 0")
        flt.add("t.category <> ALL(%s)", list(NON_SPENDING_CATEGORIES))
        key = "t.category" if group_by == "category" else "to_char(date_trunc('month', t.posted_at), 'YYYY-MM')"
        order = "total_spent DESC, key" if group_by == "category" else "key"
        groups = await db.fetch_all(
            f"""
            SELECT {key} AS key, -sum(t.amount) AS total_spent, count(*) AS transaction_count
            FROM transactions t JOIN accounts a ON a.account_id = t.account_id
            WHERE {flt.where}
            GROUP BY 1
            ORDER BY {order}
            """,
            flt.params,
        )
        total = await db.fetch_one(
            f"""
            SELECT coalesce(-sum(t.amount), 0)::numeric(12, 2) AS total_spent, count(*) AS transaction_count
            FROM transactions t JOIN accounts a ON a.account_id = t.account_id
            WHERE {flt.where}
            """,
            flt.params,
        )
        return {
            "customer_id": customer_id,
            "group_by": group_by,
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "account_id": account_id,
            "total_spent": total["total_spent"] if total else "0.00",
            "transaction_count": total["transaction_count"] if total else 0,
            "groups": groups,
        }

    return server
