"""Authorisation, decided in plain backend code by the coordinator layer.

Two questions are answered here, both from the authenticated customer_id and never
from anything a model says:

1. Which sub-agents may this customer use? (``entitlements_for``)
2. Which MCP tools may each sub-agent expose to its model? (``permitted_tools``)

Tools are allowlisted by name per agent and must also be marked read-only by their
MCP server, so a write tool added to a server later stays invisible until someone
deliberately allowlists it here. Binding ``customer_id`` into each call is done by
``mcp_gateway.ScopedToolset``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

from bank_backend.auth import DEMO_USERS
from bank_backend.mcp_gateway import ToolSpec

ACCOUNTS: Final = "accounts"
TRANSACTIONS: Final = "transactions"
SERVICE: Final = "service"
ALL_AGENTS: Final = (ACCOUNTS, TRANSACTIONS, SERVICE)

# Read-only tools each sub-agent may use, by MCP tool name.
AGENT_TOOL_ALLOWLIST: Final[dict[str, frozenset[str]]] = {
    ACCOUNTS: frozenset({"list_accounts", "get_account_balance", "get_account_details"}),
    TRANSACTIONS: frozenset({"list_transactions", "search_transactions", "get_spending_summary"}),
    SERVICE: frozenset(
        {"get_card_status", "list_branches", "search_faq", "list_support_tickets", "get_support_ticket"}
    ),
}


@dataclass(frozen=True)
class Entitlements:
    customer_id: str
    agents: frozenset[str]

    def may_use(self, agent: str) -> bool:
        return agent in self.agents


def entitlements_for(customer_id: str) -> Entitlements:
    """Every seeded demo customer may use all three agents; anyone else may use none."""
    if customer_id in DEMO_USERS.values():
        return Entitlements(customer_id, frozenset(ALL_AGENTS))
    return Entitlements(customer_id, frozenset())


def permitted_tools(agent: str, specs: Iterable[ToolSpec]) -> list[ToolSpec]:
    """The subset of a server's tools the agent's model may be shown and may call."""
    allowed = AGENT_TOOL_ALLOWLIST.get(agent, frozenset())
    return [spec for spec in specs if spec.name in allowed and spec.read_only and spec.customer_scoped]
