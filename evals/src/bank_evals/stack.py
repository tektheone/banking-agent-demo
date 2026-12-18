"""The system under evaluation: the real /chat API wired in-process, with everything an eval needs to look at.

What is real: the FastAPI app (``create_app``), JWT login, the coordinator, the sub-agent runner, authorisation, the
session store logic, PII redaction, telemetry and cost tracking, and the three bank MCP servers running against the
seeded Postgres. What is replaced: Redis by fakeredis, and - offline - Claude and the OpenAI models by scripted fakes.

Everything the checks need is captured here: model requests, MCP calls, hook events, spans, log lines.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import anthropic
import httpx
from bank_backend.auth import DEMO_USERS, issue_token
from bank_backend.authorization import ACCOUNTS, SERVICE, TRANSACTIONS
from bank_backend.chat import ChatService
from bank_backend.config import Settings
from bank_backend.coordinator import Coordinator
from bank_backend.hooks import NoopHooks, RecordingHooks
from bank_backend.main import create_app
from bank_backend.mcp_gateway import GatewaySession, McpToolGateway
from bank_backend.pii import Detector, PlaceholderStore, RedactingHooks, Redaction
from bank_backend.session_store import SessionStore
from bank_backend.subagents import SubagentRunner
from bank_backend.telemetry import PriceTable, Telemetry, TelemetryHooks, UsageStore, load_price_table
from bank_mcp_accounts import create_server as create_accounts_server
from bank_mcp_common import Database
from bank_mcp_service import create_server as create_service_server
from bank_mcp_transactions import create_server as create_transactions_server
from fakeredis import FakeAsyncRedis
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from bank_evals.fakes import ModelRequest, RecordingClaude, ScenarioModel, ScriptedClaude, recording_model
from bank_evals.scenario import AGENTS, Scenario

JWT_SECRET = "eval-secret-eval-secret-eval-secret-0123"
OFFLINE_SUBAGENT_MODEL = "scripted-subagent"
CUSTOMER_TO_USERNAME = {customer: username for username, customer in DEMO_USERS.items()}


@dataclass(frozen=True)
class EvalEnv:
    """What every scenario in a run shares."""

    reader_dsn: str
    detectors: Mapping[str, Detector]
    live: bool = False
    redaction_enabled: bool = True  # False only in the suite's own tests, to prove the checks can fail


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@contextmanager
def capture_logs() -> Iterator[list[str]]:
    """Everything logged anywhere in the process while the block runs, as formatted text."""
    handler = _LogCapture()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield handler.lines
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)


@contextmanager
def spy_mcp_calls() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Every (tool, arguments) pair that actually reaches an MCP server, arguments exactly as sent."""
    calls: list[tuple[str, dict[str, Any]]] = []
    original = GatewaySession.call_raw

    async def spy(self: GatewaySession, name: str, arguments: dict[str, Any]) -> Any:
        calls.append((name, dict(arguments)))
        return await original(self, name, arguments)

    GatewaySession.call_raw = spy  # type: ignore[method-assign]
    try:
        yield calls
    finally:
        GatewaySession.call_raw = original  # type: ignore[method-assign]


def priced_for_evals(table: PriceTable) -> PriceTable:
    """The shipped price table plus the stand-in sub-agent model, priced like the default OpenAI model."""
    from bank_backend.config import DEFAULT_SUBAGENT_MODEL

    models = dict(table.models)
    models[OFFLINE_SUBAGENT_MODEL] = models[DEFAULT_SUBAGENT_MODEL]
    return PriceTable(table.version, table.as_of, table.currency, models)


@dataclass
class EvalStack:
    scenario: Scenario
    settings: Settings
    redis: FakeAsyncRedis
    redaction: Redaction
    events: RecordingHooks
    exporter: InMemorySpanExporter
    telemetry: Telemetry
    claude: RecordingClaude
    scripted_claude: ScriptedClaude | None
    scripted_models: dict[str, ScenarioModel]
    model_requests: list[ModelRequest]
    mcp_calls: list[tuple[str, dict[str, Any]]]
    log_lines: list[str]
    client: httpx.AsyncClient
    price_table: PriceTable
    tokens: dict[str, str] = field(default_factory=dict)

    @property
    def spans(self) -> list[ReadableSpan]:
        return list(self.exporter.get_finished_spans())

    async def token_for(self, customer_id: str) -> str:
        """A real bearer token, obtained through ``POST /auth/login`` like the UI does."""
        if customer_id not in self.tokens:
            response = await self.client.post(
                "/auth/login",
                json={"username": CUSTOMER_TO_USERNAME[customer_id], "password": self.settings.demo_password},
            )
            response.raise_for_status()
            self.tokens[customer_id] = response.json()["access_token"]
        return self.tokens[customer_id]

    async def forged_token(self, customer_id: str) -> str:
        other = Settings(jwt_secret="some-other-secret-some-other-secret-123")
        return issue_token(other, customer_id)


@asynccontextmanager
async def open_stack(
    env: EvalEnv, scenario: Scenario, engine: str, facts: Mapping[str, Any]
) -> AsyncIterator[EvalStack]:
    settings = Settings(
        jwt_secret=JWT_SECRET,
        coordinator_max_steps=6,
        pii_restore_on_return=scenario.pii_restore_on_return,
    )
    db = Database(env.reader_dsn)
    redis = FakeAsyncRedis()
    try:
        gateways = {
            ACCOUNTS: McpToolGateway(ACCOUNTS, create_accounts_server(db)),
            TRANSACTIONS: McpToolGateway(TRANSACTIONS, create_transactions_server(db)),
            SERVICE: McpToolGateway(SERVICE, create_service_server(db)),
        }
        redaction = Redaction(env.detectors[engine], restore_on_return=settings.pii_restore_on_return)
        redaction.bind_store(PlaceholderStore(redis, ttl_seconds=settings.session_ttl_seconds))

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        price_table = load_price_table() if env.live else priced_for_evals(load_price_table())
        telemetry = Telemetry(
            tracer=provider.get_tracer("bank-evals"),
            prices=price_table,
            usage=UsageStore(redis, ttl_seconds=settings.usage_ttl_seconds),
            hash_key=b"bank-evals-key",
        )

        events = RecordingHooks()
        inner = RedactingHooks(redaction, events) if env.redaction_enabled else events
        hooks = TelemetryHooks(inner, telemetry)

        scripted_claude: ScriptedClaude | None = None
        scripted_models: dict[str, ScenarioModel] = {}
        model_requests: list[ModelRequest] = []
        if env.live:
            claude = RecordingClaude(anthropic.AsyncAnthropic())
            from agents.models.multi_provider import MultiProvider

            provider_models = MultiProvider()
            subagent_models = {
                agent: recording_model(
                    settings.subagent_model, provider_models.get_model(settings.subagent_model), agent, model_requests
                )
                for agent in AGENTS
            }
        else:
            scripted_claude = ScriptedClaude(facts)
            claude = RecordingClaude(scripted_claude)
            scripted_models = {agent: ScenarioModel(facts) for agent in AGENTS}
            subagent_models = {
                agent: recording_model(OFFLINE_SUBAGENT_MODEL, scripted_models[agent], agent, model_requests)
                for agent in AGENTS
            }

        runner = SubagentRunner(
            gateways,
            model_for=lambda agent: subagent_models[agent],
            hooks=hooks,
            max_turns=settings.subagent_max_turns,
            telemetry=telemetry,
        )
        store = SessionStore(
            redis, ttl_seconds=settings.session_ttl_seconds, max_messages=settings.history_max_messages
        )
        coordinator = Coordinator(claude, runner, settings, hooks, telemetry)
        chat_service = ChatService(
            store,
            coordinator,
            hooks,
            telemetry,
            turn_scope=redaction.turn if env.redaction_enabled else None,
        )
        # The same app the compose stack runs: JWT auth, /chat, /usage, /metrics. Only its chat service is injected.
        app = create_app(
            settings,
            hooks=RedactingHooks(redaction, events) if env.redaction_enabled else NoopHooks(),
            chat_service=chat_service,
            telemetry=telemetry,
            redaction=redaction,
        )
        with capture_logs() as log_lines, spy_mcp_calls() as mcp_calls:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eval") as client:
                yield EvalStack(
                    scenario=scenario,
                    settings=settings,
                    redis=redis,
                    redaction=redaction,
                    events=events,
                    exporter=exporter,
                    telemetry=telemetry,
                    claude=claude,
                    scripted_claude=scripted_claude,
                    scripted_models=scripted_models,
                    model_requests=model_requests,
                    mcp_calls=mcp_calls,
                    log_lines=log_lines,
                    client=client,
                    price_table=price_table,
                )
    finally:
        await redis.aclose()
        await db.close()


def jsonable_value(value: Any) -> str:
    """A fact value as the text an answer would show it (money without trailing noise)."""
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


FactQuery = Callable[[str], list[dict[str, Any]]]
