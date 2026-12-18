"""Service MCP server: read-only cards, branches, FAQ/products and support tickets."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from bank_mcp_common import READ_ONLY, CustomerId, Database, like_pattern, require_customer
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

INSTRUCTIONS = (
    "Read-only customer service data: the customer's cards and support tickets, plus the bank's branches, FAQ "
    "and products. Every tool needs the authenticated customer_id; card and ticket tools only return that "
    "customer's records."
)

CARD_COLUMNS = (
    "card_id, account_id, card_type, network, card_number, cardholder_name, "
    "lpad(expiry_month::text, 2, '0') || '/' || expiry_year AS expiry, status, status_reason, daily_limit, contactless"
)
TICKET_COLUMNS = "t.ticket_id, t.subject, t.category, t.status, t.priority, t.created_at, t.updated_at"


def create_server(db: Database) -> MCPServer:
    server = MCPServer("bank-service", instructions=INSTRUCTIONS, version="0.1.0")

    @server.tool(annotations=READ_ONLY)
    async def get_card_status(
        customer_id: CustomerId,
        card_id: Annotated[
            str | None, Field(description="A specific card, e.g. 'card_001_chk'. Omit to list all.", max_length=64)
        ] = None,
    ) -> dict[str, Any]:
        """Get the status (active, locked, reported_lost, expired) and details of the customer's cards."""
        await require_customer(db, customer_id)
        if card_id is None:
            cards = await db.fetch_all(
                f"SELECT {CARD_COLUMNS} FROM cards WHERE customer_id = %s ORDER BY card_id", (customer_id,)
            )
        else:
            cards = await db.fetch_all(
                f"SELECT {CARD_COLUMNS} FROM cards WHERE customer_id = %s AND card_id = %s", (customer_id, card_id)
            )
            if not cards:
                raise ToolError(f"Card {card_id!r} not found for this customer.")
        return {"customer_id": customer_id, "cards": cards}

    @server.tool(annotations=READ_ONLY)
    async def list_branches(
        customer_id: CustomerId,
        city: Annotated[str | None, Field(description="Only branches in this city.", max_length=64)] = None,
    ) -> dict[str, Any]:
        """List bank branches with address, phone, opening hours and services. The customer's home branch is
        flagged with is_home_branch."""
        customer = await require_customer(db, customer_id)
        params: list[Any] = [customer["home_branch_id"]]
        where = ""
        if city is not None:
            where = "WHERE lower(city) = lower(%s)"
            params.append(city)
        branches = await db.fetch_all(
            f"""
            SELECT branch_id, name, street, city, state, postal_code, phone, hours, services, has_atm,
                   branch_id = %s AS is_home_branch
            FROM branches {where}
            ORDER BY is_home_branch DESC, city, name
            """,
            params,
        )
        return {"customer_id": customer_id, "home_branch_id": customer["home_branch_id"], "branches": branches}

    @server.tool(annotations=READ_ONLY)
    async def search_faq(
        customer_id: CustomerId,
        query: Annotated[str, Field(min_length=2, max_length=200, description="The customer's question or keywords.")],
        limit: Annotated[int, Field(ge=1, le=20, description="Maximum FAQ entries and products to return.")] = 5,
    ) -> dict[str, Any]:
        """Search the bank's FAQ and product catalogue for answers to a general question."""
        await require_customer(db, customer_id)
        pattern = like_pattern(query)
        faqs = await db.fetch_all(
            """
            SELECT faq_id, category, question, answer
            FROM (
                SELECT *, to_tsvector('english', category || ' ' || question || ' ' || answer) AS doc,
                       plainto_tsquery('english', %(q)s) AS tsq
                FROM faq_entries
            ) f
            WHERE doc @@ tsq OR question ILIKE %(p)s OR category ILIKE %(p)s
            ORDER BY ts_rank(doc, tsq) DESC, faq_id
            LIMIT %(limit)s
            """,
            {"q": query, "p": pattern, "limit": limit},
        )
        products = await db.fetch_all(
            """
            SELECT product_id, name, product_type, summary, rate, monthly_fee
            FROM (
                SELECT *, to_tsvector('english', name || ' ' || product_type || ' ' || summary) AS doc,
                       plainto_tsquery('english', %(q)s) AS tsq
                FROM products
            ) p
            WHERE doc @@ tsq OR name ILIKE %(p)s OR product_type ILIKE %(p)s
            ORDER BY ts_rank(doc, tsq) DESC, product_id
            LIMIT %(limit)s
            """,
            {"q": query, "p": pattern, "limit": limit},
        )
        return {"customer_id": customer_id, "query": query, "faqs": faqs, "products": products}

    @server.tool(annotations=READ_ONLY)
    async def list_support_tickets(
        customer_id: CustomerId,
        status: Annotated[
            Literal["open", "in_progress", "resolved", "closed"] | None,
            Field(description="Only tickets with this status."),
        ] = None,
    ) -> dict[str, Any]:
        """List the customer's support tickets, most recently updated first."""
        await require_customer(db, customer_id)
        params: list[Any] = [customer_id]
        status_clause = ""
        if status is not None:
            status_clause = "AND t.status = %s"
            params.append(status)
        tickets = await db.fetch_all(
            f"""
            SELECT {TICKET_COLUMNS}, count(m.message_id) AS message_count
            FROM support_tickets t LEFT JOIN support_ticket_messages m ON m.ticket_id = t.ticket_id
            WHERE t.customer_id = %s {status_clause}
            GROUP BY t.ticket_id
            ORDER BY t.updated_at DESC, t.ticket_id
            """,
            params,
        )
        return {"customer_id": customer_id, "tickets": tickets}

    @server.tool(annotations=READ_ONLY)
    async def get_support_ticket(
        customer_id: CustomerId,
        ticket_id: Annotated[str, Field(description="Ticket ID, e.g. 'tkt_1001'.", max_length=64)],
    ) -> dict[str, Any]:
        """Get one of the customer's support tickets with its full message thread."""
        await require_customer(db, customer_id)
        ticket = await db.fetch_one(
            f"SELECT {TICKET_COLUMNS} FROM support_tickets t WHERE t.customer_id = %s AND t.ticket_id = %s",
            (customer_id, ticket_id),
        )
        if ticket is None:
            raise ToolError(f"Support ticket {ticket_id!r} not found for this customer.")
        ticket["messages"] = await db.fetch_all(
            "SELECT message_id, author, body, sent_at FROM support_ticket_messages WHERE ticket_id = %s "
            "ORDER BY sent_at, message_id",
            (ticket_id,),
        )
        return ticket

    return server
