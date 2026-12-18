# banking-agent-demo

Local demo of a multi-agent banking chatbot. A React + TypeScript UI talks, through an edge layer and mock
login, to a FastAPI backend whose Claude coordinator agent delegates to accounts, transactions and service
sub-agents. Each sub-agent reaches the bank's data through its own read-only MCP server. Everything runs
locally on fake data; it is an internal demo, not a product.

So far it has the seeded mock bank database, the three read-only MCP servers, and the chat API: mock login,
a Claude coordinator, three OpenAI sub-agents, authorisation and a Redis session store. PII redaction,
observability and cost tracking, the evaluation suite, the UI and the edge layer come in later phases (the
backend has one small hook interface for them, see below).

## Layout

| Path | What it is |
| --- | --- |
| `backend/` | FastAPI app: `/healthz`, `/auth/login`, `/chat`, the coordinator and the sub-agents |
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
cp .env.example .env   # then set ANTHROPIC_API_KEY and OPENAI_API_KEY (needed for /chat)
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

## Chat API

```sh
TOKEN=$(curl -s localhost:8000/auth/login -H 'content-type: application/json' \
  -d '{"username":"avery","password":"demo-password"}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/chat -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"session_id":"my-session-001","message":"What is my checking balance and what did I spend on dining?"}'
```

- `POST /auth/login` takes a demo username (`avery`, `jordan`, `riley`, `morgan`, `casey` = `cust_001` to
  `cust_005`) and the fixed demo password (`DEMO_PASSWORD`, default `demo-password`) and returns a short-lived
  HS256 JWT (`JWT_SECRET`, `JWT_TTL_SECONDS`). It is a mock: there is no identity provider.
- `POST /chat` needs that token. The body is `{"session_id", "message"}`; `session_id` is any id you choose
  (8-64 characters of `A-Za-z0-9_-`). The reply is `{"session_id", "answer", "agents": [...]}` where each entry
  names a sub-agent that ran, the request it received and the MCP tools it called (with their arguments).
  Reuse a `session_id` to continue a conversation; a session belongs to the customer who first used it.
- Errors: `401` bad or missing token, `403` someone else's session, `422` invalid body, `503` Redis is down or
  the Anthropic key is missing, `502` the Claude API failed.

### How a turn works

```
UI -> /chat (JWT) -> Coordinator (Claude, Anthropic SDK)
                        |-- ask_accounts_agent     -> Accounts agent     -> Accounts MCP server
                        |-- ask_transactions_agent -> Transactions agent -> Transactions MCP server
                        |-- ask_service_agent      -> Service agent      -> Service MCP server
                     Redis: conversation history + shared state per session
```

Claude classifies the question, calls one or more sub-agents (several in one step when the parts are
independent), and writes the answer. It politely declines write requests (transfers, locking a card, ...) and
anything unrelated to the customer's own banking; no write tool exists anywhere. Sub-agents run on the OpenAI
Agents SDK, each connected only to its own MCP server over streamable HTTP.

Settings (all optional; see `.env.example`): `COORDINATOR_MODEL` (default `claude-sonnet-5-5`),
`COORDINATOR_EFFORT`, `SUBAGENT_MODEL` (default `gpt-5.1-codex`; any OpenAI model that supports function calling
in the Responses API works), `SESSION_TTL_SECONDS`, `SESSION_HISTORY_MAX_MESSAGES`, and the MCP and Redis URLs.

### Session store

Redis holds, per session and all expiring `SESSION_TTL_SECONDS` after the last turn: the conversation history
(the last `SESSION_HISTORY_MAX_MESSAGES` messages), the owning customer, and a shared state object (accounts
already listed, the last account, card and ticket referred to, which agents ran). The coordinator writes the
shared state from sub-agent tool results after each turn; sub-agents read it as context, so "show activity on
my savings" resolves to the right `account_id` without asking again.

### Hook points for later phases

`backend/src/bank_backend/hooks.py` defines `ChatHooks`, the single seam for the next phases. `filter_text`
is called on user input, on text going into a model (delegated requests, tool results) and on model output and
the final answer, which is where PII redaction plugs in. `record` receives an event for every model call (with
token counts), tool call and authorisation decision, which is where tracing and the cost tracker plug in. The
default `NoopHooks` does nothing. Pass your own object to `create_app(hooks=...)`.

## Observability and cost

Every `/chat` request is one OpenTelemetry trace; the backend also exposes Prometheus metrics and a per-session
cost report. The tracing stack is optional and lives behind the compose `observability` profile; `make test` and
a plain `make up` do not need it.

```sh
make up-observability     # `make up` + Langfuse, Prometheus, cAdvisor, node-exporter, Grafana (first start pulls ~2 GB)
make down-observability   # stop it all (volumes are kept; `make reset` also deletes them)
```

| Where | What you see | Login |
| --- | --- | --- |
| Langfuse, http://localhost:3100 | One trace per chat: coordinator turns, each sub-agent call, each LLM call (model, tokens, cost, prompt and completion) and each MCP tool call (name, arguments, latency, errors) | `demo@bank-demo.local` / `bank-demo-local` |
| Grafana, http://localhost:3001 | Dashboards *agent activity* (requests, agent / tool / LLM call counts, latency, errors), *infrastructure* (CPU, memory, disk per container and for the host) and *cost* (tokens and USD by agent, model, session) | anonymous viewer, or `admin` / `admin` |
| Prometheus, http://localhost:9090 | Raw metrics and targets (Status > Targets) | none |
| Backend, `GET /metrics` | The `bank_*` metrics Prometheus scrapes | none |
| Backend, `GET /usage` | Tokens and cost per session for the signed-in customer (JWT required, own sessions only; `?session_id=` narrows it) | bearer token |

```sh
curl -s localhost:8000/usage -H "authorization: Bearer $TOKEN"
```

Dashboards, datasources and the Prometheus scrape config are files under `infra/observability/` and load
automatically; the Langfuse project and its API keys are created on first start from `LANGFUSE_INIT_*` in
`docker-compose.yml` (throwaway local values). Ports can be changed with `LANGFUSE_PORT`, `GRAFANA_PORT` and
`PROMETHEUS_PORT`.

How it works:

- Spans are created where the phase-2 hook points are (`backend/src/bank_backend/telemetry/`). The backend exports
  them over OTLP/HTTP only when `TELEMETRY_ENABLED=true`, to the endpoint in the standard
  `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_HEADERS` variables (compose points them at Langfuse). With
  it off nothing is exported and the backend behaves as before.
- Customer and session ids appear on spans and metric labels only as salted hashes (`bank.customer`,
  `bank.session`); the raw customer id is also scrubbed from prompt and completion text. Tool-call arguments
  never include `customer_id`. All free text on spans passes through `redact_for_telemetry`
  (`telemetry/redaction.py`), a pass-through today, which is where the PII phase plugs in.
- **Cost tracker.** Each LLM call is priced from tokens x the per-million price in
  `backend/src/bank_backend/telemetry/model_prices.toml` (versioned and dated; edit it when prices change, or point
  `MODEL_PRICES_FILE` at your own copy). Cost is a span attribute (`bank.cost.usd`), the Prometheus counters
  `bank_llm_cost_usd_total` and `bank_llm_tokens_total` (labels `agent`, `model`, `session`, `customer`), and the
  `/usage` totals, which are kept in Redis for `USAGE_TTL_SECONDS` (7 days). A model missing from the table costs 0
  and increments `bank_llm_unpriced_calls_total`. Prompt-cache discounts are not modelled, so costs are upper bounds.
- CPU, memory and disk come from cAdvisor (per container) and node-exporter (host); on Docker Desktop the "host"
  is the Docker VM. cAdvisor needs a Linux Docker engine's cgroups and may show fewer labels on macOS.

## Security boundary

The Coordinator Agent handles authorisation, and no `customer_id` is ever chosen by an LLM. The MCP servers
trust the `customer_id` they are given, so the backend enforces the boundary in plain code
(`authorization.py`, `mcp_gateway.py`):

1. The customer comes only from the verified JWT; the request body's fields are never used to pick one.
2. `customer_id` is removed from every MCP tool schema before any model sees it, so neither Claude nor the
   OpenAI sub-agents have a parameter to fill in.
3. Every tool call goes through one wrapper that drops any `customer_id` a model supplies anyway, rejects
   arguments the stripped schema does not declare, and injects the session's customer_id.
4. Which sub-agents a customer may use (`entitlements_for`) and which read-only tools each sub-agent may call
   (an allowlist by name, also requiring the server's read-only hint) are decided in code. Claude is shown only
   permitted delegation tools, and each delegation is checked again when it runs.
5. A session id is bound to its first customer in Redis; anyone else gets `403`.

`backend/tests/test_cross_customer_isolation.py` proves this with models scripted to be fully prompt-injected
(asking for another customer's data, passing their `customer_id`, naming their account, ticket and card IDs):
every MCP call still carries the signed-in customer and other customers' records come back as "not found".
This is demo-grade: the mock login, the shared demo password and the MCP ports (published on `127.0.0.1` only)
are not a production auth design. The Agents SDK's tracing, which would upload prompts to OpenAI, is switched off.

## Test it

```sh
make install
make test        # offline: no API keys, Claude and OpenAI are replaced by scripted fakes; Redis by fakeredis
make lint
make test-live   # optional: one real Claude + OpenAI round trip, skipped unless both API keys are set
```

`make test` starts an embedded Postgres automatically; set `TEST_DATABASE_URL` to use your own server. The MCP
servers in the chat tests are the real ones, running in-process against that database.

The seed SQL in `infra/db/init/02_seed.sql` is generated: edit `infra/db/generate_seed.py`, then run
`make seed-sql`. Dates in it are relative to the day the database is created, so the 90 days of transactions
are always recent.
