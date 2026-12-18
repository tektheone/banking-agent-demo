# banking-agent-demo

Local demo of a multi-agent banking chatbot. A React + TypeScript UI talks, through an edge layer and mock
login, to a FastAPI backend whose Claude coordinator agent delegates to accounts, transactions and service
sub-agents. Each sub-agent reaches the bank's data through its own read-only MCP server. Everything runs
locally on fake data; it is an internal demo, not a product.

This first phase contains the project skeleton, the seeded mock bank database and the three MCP servers.
Agents, PII redaction, observability, the UI and the edge layer come in later phases.

## Layout

| Path | What it is |
| --- | --- |
| `backend/` | FastAPI app (`/healthz` only for now) |
| `mcp_servers/accounts` | Accounts MCP server: `list_accounts`, `get_account_balance`, `get_account_details` |
| `mcp_servers/transactions` | Transactions MCP server: `list_transactions`, `search_transactions`, `get_spending_summary` |
| `mcp_servers/service` | Service MCP server: `get_card_status`, `list_branches`, `search_faq`, `list_support_tickets`, `get_support_ticket` |
| `mcp_servers/common` | Shared read-only database access and server helpers |
| `infra/db` | Postgres schema, generated seed data and the read-only `bank_reader` role |
| `frontend/` | Placeholder for the UI |

Every MCP tool is read-only and takes a `customer_id`; it only ever returns that customer's data. The servers
connect as `bank_reader`, which can only `SELECT`. Demo customers are `cust_001` to `cust_005`.

## Requirements

- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 and all packages)
- Docker with Compose, for `make up`

## Run it

```sh
cp .env.example .env   # optional for now; API keys are only needed by later phases
make up                # build and start Postgres, Redis, the backend and the three MCP servers
```

| Service | URL |
| --- | --- |
| Backend | http://127.0.0.1:8000/healthz |
| Accounts MCP | http://127.0.0.1:8101/mcp |
| Transactions MCP | http://127.0.0.1:8102/mcp |
| Service MCP | http://127.0.0.1:8103/mcp |

Each MCP server also answers `GET /healthz`. `make down` stops the stack; `make reset` also deletes the
database volume so the seed data reloads on the next `make up`.

## Security boundary

The Coordinator Agent handles authorisation, so a `customer_id` must never be chosen by an LLM. The MCP
servers trust the `customer_id` they are given. The agents phase will bind `customer_id` from the
authenticated session in trusted backend code and hide it from the tool schemas that models see; until then
nothing enforces this. The MCP server ports are published on `127.0.0.1` only, for local demo use.

## Test it

```sh
make install
make test   # starts an embedded Postgres automatically; set TEST_DATABASE_URL to use your own server
make lint
```

The seed SQL in `infra/db/init/02_seed.sql` is generated: edit `infra/db/generate_seed.py`, then run
`make seed-sql`. Dates in it are relative to the day the database is created, so the 90 days of transactions
are always recent.
