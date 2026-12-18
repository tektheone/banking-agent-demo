"""Cross-server guarantees: per-customer isolation, read-only access and the HTTP transport."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from datetime import date, datetime
from decimal import Decimal

import httpx
import psycopg
import pytest
import uvicorn
from bank_mcp_accounts import create_server as create_accounts
from bank_mcp_common import Database, add_health_route, jsonable, like_pattern
from bank_mcp_service import create_server as create_service
from bank_mcp_transactions import create_server as create_transactions
from mcp import Client
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import PoolTimeout

pytestmark = pytest.mark.anyio

CUSTOMERS = ["cust_001", "cust_002", "cust_003", "cust_004", "cust_005"]


@pytest.mark.parametrize("customer_id", CUSTOMERS)
async def test_every_listing_tool_returns_only_the_callers_records(connect, admin_query, customer_id) -> None:
    def owned(sql: str) -> set[str]:
        return {next(iter(r.values())) for r in admin_query(sql, (customer_id,))}

    own_accounts = owned("SELECT account_id FROM accounts WHERE customer_id = %s")
    own_cards = owned("SELECT card_id FROM cards WHERE customer_id = %s")
    own_tickets = owned("SELECT ticket_id FROM support_tickets WHERE customer_id = %s")
    own_txns = owned(
        "SELECT t.transaction_id FROM transactions t JOIN accounts a USING (account_id) WHERE a.customer_id = %s"
    )

    async with connect(create_accounts) as accounts:
        listed = await accounts.ok("list_accounts", customer_id=customer_id)
        assert {a["account_id"] for a in listed["accounts"]} == own_accounts
        for account_id in own_accounts:
            details = await accounts.ok("get_account_details", customer_id=customer_id, account_id=account_id)
            assert details["customer_id"] == customer_id

    async with connect(create_transactions) as transactions:
        listed = await transactions.ok("list_transactions", customer_id=customer_id, limit=200)
        assert {t["transaction_id"] for t in listed["transactions"]} == own_txns
        # Merchants shared by every customer must still only return the caller's rows.
        for query in ("Fresh", "QuickPay", "Acme", "Card"):
            found = await transactions.ok("search_transactions", customer_id=customer_id, query=query, limit=100)
            assert {t["transaction_id"] for t in found["transactions"]} <= own_txns

    async with connect(create_service) as service:
        cards = await service.ok("get_card_status", customer_id=customer_id)
        assert {c["card_id"] for c in cards["cards"]} == own_cards
        tickets = await service.ok("list_support_tickets", customer_id=customer_id)
        assert {t["ticket_id"] for t in tickets["tickets"]} == own_tickets


@pytest.mark.parametrize("customer_id", CUSTOMERS)
async def test_no_customer_can_open_another_customers_records(connect, admin_query, customer_id) -> None:
    foreign_accounts = [
        r["account_id"] for r in admin_query("SELECT account_id FROM accounts WHERE customer_id <> %s", (customer_id,))
    ]
    foreign_cards = [
        r["card_id"] for r in admin_query("SELECT card_id FROM cards WHERE customer_id <> %s", (customer_id,))
    ]
    foreign_tickets = [
        r["ticket_id"]
        for r in admin_query("SELECT ticket_id FROM support_tickets WHERE customer_id <> %s", (customer_id,))
    ]

    async with connect(create_accounts) as accounts:
        for account_id in foreign_accounts:
            for tool in ("get_account_balance", "get_account_details"):
                await accounts.error(tool, customer_id=customer_id, account_id=account_id)
    async with connect(create_transactions) as transactions:
        for account_id in foreign_accounts:
            await transactions.error("list_transactions", customer_id=customer_id, account_id=account_id)
    async with connect(create_service) as service:
        for card_id in foreign_cards:
            await service.error("get_card_status", customer_id=customer_id, card_id=card_id)
        for ticket_id in foreign_tickets:
            await service.error("get_support_ticket", customer_id=customer_id, ticket_id=ticket_id)


async def test_database_sessions_are_read_only(db: Database) -> None:
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        await db.fetch_all("UPDATE accounts SET current_balance = 0 WHERE account_id = 'acc_001_chk'")


def test_reader_role_cannot_write_even_outside_read_only_mode(bank_reader_dsn: str) -> None:
    with psycopg.connect(bank_reader_dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM transactions")


def test_jsonable_keeps_money_exact_and_dates_iso() -> None:
    row = {"amount": Decimal("-12.50"), "on": date(2026, 1, 2), "at": datetime(2026, 1, 2, 3, 4), "tags": ["a"]}
    assert jsonable(row) == {"amount": "-12.50", "on": "2026-01-02", "at": "2026-01-02T03:04:00", "tags": ["a"]}


def test_like_pattern_escapes_wildcards() -> None:
    assert like_pattern("50%_off\\") == "%50\\%\\_off\\\\%"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize(
    ("create_server", "tool", "arguments"),
    [
        (create_accounts, "list_accounts", {"customer_id": "cust_001"}),
        (create_transactions, "list_transactions", {"customer_id": "cust_001", "limit": 3}),
        (create_service, "list_branches", {"customer_id": "cust_001"}),
    ],
)
async def test_servers_work_over_streamable_http(bank_reader_dsn, create_server, tool, arguments) -> None:
    db = Database(bank_reader_dsn)
    server = create_server(db)
    add_health_route(server, db)
    port = _free_port()
    http = uvicorn.Server(uvicorn.Config(server.streamable_http_app(), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=http.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not http.started:
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.05)
        async with httpx.AsyncClient() as client:
            health = await client.get(f"http://127.0.0.1:{port}/healthz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            result = await client.call_tool(tool, arguments)
        assert not result.is_error, result.content
        assert result.structured_content["customer_id"] == "cust_001"
    finally:
        http.should_exit = True
        thread.join(timeout=10)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


async def test_database_recovers_when_postgres_was_down_at_first_use(bank_reader_dsn) -> None:
    # Clients reach Postgres through a local TCP port that refuses connections until "Postgres comes up".
    params = conninfo_to_dict(bank_reader_dsn)
    host = params.get("host") or "localhost"
    target_port = int(params.get("port") or 5432)
    port = _free_port()
    db = Database(make_conninfo("", **{**params, "host": "127.0.0.1", "port": str(port)}), timeout=1)

    async def forward(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        if host.startswith("/"):
            reader, writer = await asyncio.open_unix_connection(f"{host}/.s.PGSQL.{target_port}")
        else:
            reader, writer = await asyncio.open_connection(host, target_port)
        await asyncio.gather(_pipe(client_reader, writer), _pipe(reader, client_writer))

    proxy = None
    try:
        with pytest.raises(PoolTimeout):
            await db.fetch_one("SELECT 1 AS ok")

        proxy = await asyncio.start_server(forward, "127.0.0.1", port)
        deadline = time.monotonic() + 30
        while True:
            try:
                assert await db.fetch_one("SELECT 1 AS ok") == {"ok": 1}
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
    finally:
        await db.close()
        if proxy is not None:
            proxy.close()
