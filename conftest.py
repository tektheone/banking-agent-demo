"""Shared pytest fixtures: a throwaway Postgres database loaded with the mock bank.

Set ``TEST_DATABASE_URL`` to an admin connection string for an existing Postgres
server (CI does this). Without it, an embedded Postgres is started via
``pgserver`` so ``make test`` needs no external services.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from bank_mcp_common import Database
from mcp import Client
from mcp.server.mcpserver import MCPServer
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

INIT_SQL_DIR = Path(__file__).resolve().parent / "infra" / "db" / "init"
READER_USER = "bank_reader"
READER_PASSWORD = "bank_reader_local_only"


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="session")
def pg_admin_dsn() -> Iterator[str]:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        yield url
        return
    import pgserver

    data_dir = tempfile.mkdtemp(prefix="bankpg")
    server = pgserver.get_server(data_dir, cleanup_mode="stop")
    try:
        yield server.get_uri()
    finally:
        server.cleanup()
        shutil.rmtree(data_dir, ignore_errors=True)


def _with_db(dsn: str, **overrides: Any) -> str:
    params = conninfo_to_dict(dsn)
    params.update(overrides)
    return make_conninfo("", **params)


@pytest.fixture(scope="session")
def bank_admin_dsn(pg_admin_dsn: str) -> Iterator[str]:
    """Admin connection string for a freshly created and seeded bank database."""
    name = f"bank_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(pg_admin_dsn, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    dsn = _with_db(pg_admin_dsn, dbname=name)
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            for script in sorted(INIT_SQL_DIR.glob("*.sql")):
                conn.execute(script.read_text())
        yield dsn
    finally:
        with psycopg.connect(pg_admin_dsn, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def bank_reader_dsn(bank_admin_dsn: str) -> str:
    """Connection string for the same database as the read-only ``bank_reader`` role."""
    return _with_db(bank_admin_dsn, user=READER_USER, password=READER_PASSWORD)


@pytest.fixture(scope="session")
def admin_query(bank_admin_dsn: str) -> Callable[..., list[dict[str, Any]]]:
    """Run a query directly against the test database, for computing expected results."""

    def run(sql: str, params: Any = None) -> list[dict[str, Any]]:
        with psycopg.connect(bank_admin_dsn, row_factory=dict_row) as conn:
            return conn.execute(sql, params).fetchall()

    return run


@pytest.fixture
async def db(bank_reader_dsn: str) -> AsyncIterator[Database]:
    database = Database(bank_reader_dsn)
    try:
        yield database
    finally:
        await database.close()


class ToolCaller:
    """Calls MCP tools through a real client session and unpacks the results."""

    def __init__(self, client: Client) -> None:
        self.client = client

    async def ok(self, name: str, **arguments: Any) -> dict[str, Any]:
        result = await self.client.call_tool(name, arguments)
        assert not result.is_error, f"{name} failed: {result.content}"
        assert isinstance(result.structured_content, dict)
        return result.structured_content

    async def error(self, name: str, **arguments: Any) -> str:
        result = await self.client.call_tool(name, arguments)
        assert result.is_error, f"{name} unexpectedly succeeded: {result.structured_content}"
        return " ".join(getattr(block, "text", "") for block in result.content)


@pytest.fixture
def connect(db: Database) -> Callable[[Callable[[Database], MCPServer]], Any]:
    """``async with connect(create_server) as tools`` opens an in-process MCP client session."""

    @asynccontextmanager
    async def _connect(create_server: Callable[[Database], MCPServer]) -> AsyncIterator[ToolCaller]:
        async with Client(create_server(db)) as client:
            yield ToolCaller(client)

    return _connect
