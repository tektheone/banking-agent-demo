"""Building blocks every bank MCP server shares."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from bank_mcp_common.db import Database

CustomerId = Annotated[
    str,
    Field(
        description="ID of the authenticated customer, e.g. 'cust_001'. Results are limited to this customer's data.",
        min_length=1,
        max_length=64,
    ),
]

# Every bank MCP tool is a pure read against the bank's own database.
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

DEFAULT_DATABASE_URL = "postgresql://bank_reader:bank_reader_local_only@localhost:5432/bank"


async def require_customer(db: Database, customer_id: str) -> dict:
    """Return the customer's row, or fail the tool call if the customer is unknown."""
    row = await db.fetch_one(
        "SELECT customer_id, full_name, home_branch_id FROM customers WHERE customer_id = %s",
        (customer_id,),
    )
    if row is None:
        raise ToolError(f"Unknown customer_id {customer_id!r}.")
    return row


def add_health_route(server: MCPServer, db: Database) -> None:
    """Expose ``GET /healthz`` that also checks the database is reachable."""

    @server.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(_: Request) -> JSONResponse:
        try:
            await db.fetch_one("SELECT 1 AS ok")
        except Exception as exc:  # health check reports, never raises
            return JSONResponse({"status": "error", "detail": type(exc).__name__}, status_code=503)
        return JSONResponse({"status": "ok", "server": server.name})


def run_server(create_server: Callable[[Database], MCPServer], default_port: int) -> None:
    """Run a bank MCP server over streamable HTTP, configured from the environment.

    ``DATABASE_URL``  Postgres connection string (should use the read-only role).
    ``MCP_HOST``      bind address, default ``127.0.0.1``.
    ``MCP_PORT``      port, default ``default_port``.
    """
    db = Database(os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL))
    server = create_server(db)
    add_health_route(server, db)
    server.run(
        "streamable-http",
        host=os.environ.get("MCP_HOST", "127.0.0.1"),
        port=int(os.environ.get("MCP_PORT", str(default_port))),
    )
