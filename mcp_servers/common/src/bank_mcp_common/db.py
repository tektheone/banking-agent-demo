"""Read-only Postgres access shared by the bank MCP servers."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

Params = Sequence[Any] | Mapping[str, Any] | None


class Database:
    """A lazily opened connection pool whose sessions are read-only.

    Every connection is opened with ``default_transaction_read_only=on``, so even
    a buggy query cannot write; the ``bank_reader`` role enforces the same thing
    again at the database level.
    """

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 5) -> None:
        self._pool = AsyncConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            open=False,
            kwargs={
                "autocommit": True,
                "row_factory": dict_row,
                "options": "-c default_transaction_read_only=on",
            },
        )
        self._opened = False
        self._lock = asyncio.Lock()

    async def _ready(self) -> AsyncConnectionPool:
        if not self._opened:
            async with self._lock:
                if not self._opened:
                    await self._pool.open(wait=True)
                    self._opened = True
        return self._pool

    async def fetch_all(self, sql: str, params: Params = None) -> list[dict[str, Any]]:
        pool = await self._ready()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            return [jsonable(row) for row in await cur.fetchall()]

    async def fetch_one(self, sql: str, params: Params = None) -> dict[str, Any] | None:
        rows = await self.fetch_all(sql, params)
        return rows[0] if rows else None

    async def close(self) -> None:
        if self._opened:
            await self._pool.close()
            self._opened = False


def jsonable(row: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a database row into JSON-friendly values.

    Money stays exact: ``Decimal`` becomes a string such as ``"12.50"``.
    """
    return {key: _convert(value) for key, value in row.items()}


def _convert(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, list):
        return [_convert(v) for v in value]
    return value


def like_pattern(text: str) -> str:
    """Build a case-insensitive substring pattern with LIKE wildcards escaped."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"
