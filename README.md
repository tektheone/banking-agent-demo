# banking-agent-demo

Local demo of a multi-agent banking chatbot. A React + TypeScript UI talks, through an edge layer and mock
login, to a FastAPI backend whose Claude coordinator agent delegates to accounts, transactions and service
sub-agents. Each sub-agent reaches the bank's data through its own read-only MCP server. Everything runs
locally on fake data; it is an internal demo, not a product.

So far it has the seeded mock bank database, the three read-only MCP servers, the chat API (mock login, a
Claude coordinator, three OpenAI sub-agents, authorisation, a Redis session store and PII redaction), the React
chat UI and the local edge layer (gateway and WAF). Observability and cost tracking and the evaluation suite
come in later phases (the backend has one small hook interface for them, see below).

## Layout

| Path | What it is |
| --- | --- |
| `backend/` | FastAPI app: `/healthz`, `/auth/login`, `/chat`, the coordinator and the sub-agents |
| `mcp_servers/accounts` | Accounts MCP server: `list_accounts`, `get_account_balance`, `get_account_details` |
| `mcp_servers/transactions` | Transactions MCP server: `list_transactions`, `search_transactions`, `get_spending_summary` |
| `mcp_servers/service` | Service MCP server: `get_card_status`, `list_branches`, `search_faq`, `list_support_tickets`, `get_support_ticket` |
| `mcp_servers/common` | Shared read-only database access and server helpers |
| `infra/db` | Postgres schema, generated seed data and the read-only `bank_reader` role |
| `frontend/` | React + TypeScript chat UI (Vite, Vitest) |
| `infra/gateway` | Edge gateway: nginx config, security headers, and the Dockerfile that builds the UI into the image |
| `infra/smoke` | Edge smoke test and the fake Claude it uses |

Every MCP tool is read-only and takes a `customer_id`; it only ever returns that customer's data. The servers
connect as `bank_reader`, which can only `SELECT`. Demo customers are `cust_001` to `cust_005`.

## Requirements

- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 and all packages)
- Docker with Compose, for `make up`
- Node.js 20.19+ (22 recommended), only to work on the UI outside Docker (`make ui-check`, `make ui-dev`)

## Run it

```sh
cp .env.example .env   # then set ANTHROPIC_API_KEY and OPENAI_API_KEY (needed for /chat)
make up                # build and start Postgres, Redis, the backend, the three MCP servers, the WAF and the gateway
```

Then open **http://127.0.0.1:8080**, pick a demo customer (`avery`, `jordan`, `riley`, `morgan` or `casey`) and
sign in with the demo password (`DEMO_PASSWORD`, default `demo-password`). Without `ANTHROPIC_API_KEY` and
`OPENAI_API_KEY` the UI works but each question ends in a "key is missing" error; `make smoke` (below) runs the
same path against a fake model.

| Service | URL |
| --- | --- |
| **Gateway: UI and API** | http://127.0.0.1:8080 (`/api/...`; health at `/healthz` and `/api/healthz`) |
| Accounts MCP | http://127.0.0.1:8101/mcp |
| Transactions MCP | http://127.0.0.1:8102/mcp |
| Service MCP | http://127.0.0.1:8103/mcp |

Each MCP server also answers `GET /healthz`. `make down` stops the stack; `make reset` also deletes the
database volume so the seed data reloads on the next `make up`.

The gateway is the only service published for browser traffic. The backend and the WAF are not published at
all, and the MCP servers, Postgres and Redis are bound to `127.0.0.1` for development only (the MCP servers
have no authentication of their own, so keep it that way). To call the API from a terminal, go through the
gateway: `/api/auth/login` and `/api/chat` below.

## Request path

```
browser (React UI)
   |  http://127.0.0.1:8080
   v
gateway  nginx: serves the built UI; per-IP rate limits, connection / body-size limits, timeouts, security
   |     headers; /api/chat must carry a bearer token
   v
waf      nginx + ModSecurity + OWASP Core Rule Set (blocking mode)
   v
backend  FastAPI: verifies the JWT, runs the Coordinator agent -> sub-agents -> MCP servers   (+ Redis, Postgres)
```

The UI only ever calls `/api/auth/login` and `/api/chat` on its own origin. See [Edge layer](#edge-layer).

## Chat API

Through the gateway (the `/api` prefix is stripped before the request reaches the backend):

```sh
TOKEN=$(curl -s localhost:8080/api/auth/login -H 'content-type: application/json' \
  -d '{"username":"avery","password":"demo-password"}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8080/api/chat -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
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
the final answer, which is where PII redaction plugs in (see PII redaction below). `record` receives an event for every model call (with
token counts), tool call and authorisation decision, which is where tracing and the cost tracker plug in. The
base `NoopHooks` does nothing, while the app's default is `RedactingHooks`. Pass your own object to `create_app(hooks=...)`.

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
| Grafana, http://localhost:3001 | Dashboards *agent activity* (requests, agent / tool / LLM call counts, latency, errors), *infrastructure* (CPU, memory, disk per container and for the host) and *cost* (tokens and USD by agent and model) | anonymous viewer, or `admin` / `admin` |
| Prometheus, http://localhost:9090 | Raw metrics and targets (Status > Targets) | none |
| Backend, `GET /metrics` | The `bank_*` metrics Prometheus scrapes | none |
| Backend, `GET /usage` | Tokens and cost per session for the signed-in customer (JWT required, own sessions only; `?session_id=` narrows it) | bearer token |

```sh
# the backend is not published; call it from inside the compose network
docker compose exec backend python -c "import urllib.request as u;print(u.urlopen(u.Request('http://localhost:8000/usage',headers={'authorization':'Bearer $TOKEN'})).read().decode())"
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
- Customer and session ids appear on spans only as salted hashes (`bank.customer`,
  `bank.session`); the raw customer id is also scrubbed from prompt and completion text. Tool-call arguments
  never include `customer_id`. All free text on spans passes through `redact_for_telemetry`
  (`telemetry/redaction.py`), which delegates to the PII package's masking.
- **Cost tracker.** Each LLM call is priced from tokens x the per-million price in
  `backend/src/bank_backend/telemetry/model_prices.toml` (versioned and dated; edit it when prices change, or point
  `MODEL_PRICES_FILE` at your own copy). Cost is a span attribute (`bank.cost.usd`), the Prometheus counters
  `bank_llm_cost_usd_total` and `bank_llm_tokens_total` (labels `agent`, `model` and, for tokens, `direction`), and the
  `/usage` totals, which are kept in Redis for `USAGE_TTL_SECONDS` (7 days). A model missing from the table costs 0
  and increments `bank_llm_unpriced_calls_total`. Prompt-cache discounts are not modelled, so costs are upper bounds.
- CPU, memory and disk come from cAdvisor (per container) and node-exporter (host); on Docker Desktop the "host"
  is the Docker VM. cAdvisor needs a Linux Docker engine's cgroups and may show fewer labels on macOS.

## Chat UI

`frontend/` is a Vite + React + TypeScript app: a login screen (pick a seeded customer, enter the demo
password), a chat view with message history, loading and error states (with a Retry button), and, under each
answer, a collapsible "agents and tools" panel built from the `agents` list in the `/chat` response. Chat
sessions are kept in the browser (`localStorage`, per customer, one backend `session_id` per chat); the token
lives in `sessionStorage`, so closing the tab signs you out. A rejected token returns you to the login screen
with your chats intact.

```sh
make ui-install   # npm ci
make ui-check     # lint, typecheck, Vitest tests, production build (what CI runs)
make ui-dev       # hot-reload dev server on http://127.0.0.1:5173, proxies /api to the gateway on :8080
```

## Edge layer

Two nginx containers stand in for the edge of a real deployment (WAF, DDoS protection, API gateway). They are
configured in `docker-compose.yml` and `infra/gateway/`.

- **`gateway`** (`infra/gateway/templates/default.conf.template`) serves the built UI and proxies only the
  routes the UI needs (`/api/auth/login`, `/api/chat`, `/api/healthz`; everything else under `/api` is a 404,
  so the backend's `/docs` is not exposed).
  - Per-IP rate limits (429 beyond them): 20 requests/s overall, 10/min on `/api/auth/login` and 30/min on
    `/api/chat`, each with a small burst. Change them with `EDGE_RATE_GENERAL`, `EDGE_RATE_LOGIN` and
    `EDGE_RATE_CHAT` in `.env`. At most 20 concurrent connections per IP.
  - Request bodies over 32 KB are refused (413); header, body, keep-alive and send timeouts of 10-15 s
    (slow-client protection); upstream reads time out after 120 s.
  - `Content-Security-Policy`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`,
    `Permissions-Policy` and cross-origin headers on every response; `server_tokens off`.
  - `/api/chat` without an `Authorization: Bearer ...` header gets a 401 right at the gateway. It only checks
    that a token is present; the backend still verifies the JWT.
- **`waf`** is the `owasp/modsecurity-crs` nginx image: ModSecurity v3 with the OWASP Core Rule Set at
  paranoia level 1, `SecRuleEngine On` (blocking; anomaly score threshold 5). Requests that trip it get a 403.
  Set `MODSEC_RULE_ENGINE: DetectionOnly` on the `waf` service to log instead of block (`docker compose logs
  waf`). A WAF can have false positives: a chat message that reads like SQL may be blocked, and the UI says so.

Behind Docker Desktop every browser request arrives from the same bridge address, so "per IP" is effectively
"per machine" here. This is a local stand-in, not real DDoS protection or TLS.

### Smoke test

```sh
make smoke   # start the stack with a fake Claude, then run infra/smoke/smoke_test.py
```

`docker-compose.smoke.yml` points the backend's Anthropic client at `infra/smoke/fake_anthropic.py`, so no API
keys are needed. The script (Python standard library only) checks that the UI and security headers are served,
`/api/chat` without a token is a 401, a SQL-injection-looking request is blocked by the WAF (403) while a normal
one passes, login then chat reaches the backend and returns the fake model's answer, the backend is not
published on the host, and the login rate limit answers 429 after its threshold. It runs in CI (the `compose`
job). Run it against an already-running stack with `python3 infra/smoke/smoke_test.py` (`GATEWAY_URL`,
`SMOKE_PASSWORD` override the defaults). It leaves the login allowance used up for about a minute.

### PII redaction

`backend/src/bank_backend/pii/` keeps personal data away from every model and from the logs. It plugs into the
hook points above (`RedactingHooks` is the default hooks object):

- Redacted: the customer's message before any model sees it, every MCP tool result before a model reads it, the
  session context in prompts, delegated requests, and model output before it is stored or returned.
- Detected: names, emails, phone numbers, card numbers (Luhn-checked), account and routing numbers, SSN-like ids
  and street addresses. Detection is Presidio's analyzer (spaCy `en_core_web_sm` for names, plus its built-in
  recognisers) combined with regex rules; JSON field names such as `card_number` also say what a value is.
  `PII_ENGINE=regex` uses the regex rules alone (deterministic, no model; the tests default to it).
- Placeholders are stable: the same value is always `<CARD_1>`, `<PERSON_2>`, ... for the whole session, whatever
  its formatting. The mapping is held server-side in Redis (`chat:session:<id>:pii`, same TTL as the session) and
  never sent to a model or logged. Conversation history stores the placeholder form.
- Restore: placeholders a model puts in tool arguments (for example a search term) become the real value before the
  MCP call, and the answer returned to the signed-in customer has real values put back. Set
  `PII_RESTORE_ON_RETURN=false` to show placeholders instead.
- Logs: every log record (message, arguments, exception text) is masked as `[REDACTED:CARD]` and the like, using the
  regex rules plus values the current session has already seen. `redact_for_telemetry(text)` (and
  `redact_data_for_telemetry(obj)`) in `bank_backend.pii` give the observability phase the same masking.
- Limits: statistical name recognition is imperfect (spaCy small), so a name that never appeared in a tool field and
  is not in a recognisable spot can slip through; lower-case street addresses are not detected. Branch phone numbers
  and addresses are treated as PII too, so with restore off they show as placeholders. The mapping in Redis is not
  encrypted. Two messages in one session at the same time are serialised (the second gets `409` if it waits 30 s).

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
