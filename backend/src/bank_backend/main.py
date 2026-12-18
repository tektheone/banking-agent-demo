"""FastAPI application: health check, mock login and the chat endpoint."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import anthropic
from agents import set_tracing_disabled
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

from bank_backend.auth import AuthError, CurrentCustomer, authenticate, get_settings, issue_token
from bank_backend.chat import ChatResult, ChatService
from bank_backend.config import Settings
from bank_backend.coordinator import Coordinator
from bank_backend.hooks import ChatHooks
from bank_backend.mcp_gateway import McpToolGateway
from bank_backend.pii import (
    PlaceholderStore,
    RedactingHooks,
    Redaction,
    SessionBusyError,
    build_redaction,
    install_log_redaction,
    set_default_redaction,
)
from bank_backend.session_store import SESSION_ID_PATTERN, SessionAccessError, SessionStore
from bank_backend.subagents import SubagentRunner
from bank_backend.telemetry import METRICS_CONTENT_TYPE, Telemetry, TelemetryHooks, UsageStore, build_telemetry
from bank_backend.telemetry.usage import PricingInfo, UsageResponse, total_of

log = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 4000


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    customer_id: str


class ChatRequest(BaseModel):
    session_id: str = Field(pattern=SESSION_ID_PATTERN, description="Client-chosen id, 8-64 chars of [A-Za-z0-9_-].")
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class ToolCallInfo(BaseModel):
    tool: str
    arguments: dict
    ok: bool


class AgentCallInfo(BaseModel):
    agent: str
    request: str
    ok: bool
    tools: list[ToolCallInfo]


class ChatResponse(BaseModel):
    session_id: str
    answer: str
    agents: list[AgentCallInfo]


def _response(result: ChatResult) -> ChatResponse:
    return ChatResponse(
        session_id=result.session_id,
        answer=result.answer,
        agents=[
            AgentCallInfo(
                agent=call.agent,
                request=call.request,
                ok=call.ok,
                tools=[ToolCallInfo(tool=t.tool, arguments=t.arguments, ok=t.ok) for t in call.tools],
            )
            for call in result.agent_calls
        ],
    )


class _LazyChatService:
    """Builds the real service on first use, so importing the app never needs API keys or Redis."""

    def __init__(self, settings: Settings, hooks: ChatHooks, redaction: Redaction, telemetry: Telemetry) -> None:
        self._settings = settings
        self._hooks = hooks
        self._redaction = redaction
        self._telemetry = telemetry
        self._service: ChatService | None = None
        self.redis: Redis | None = None

    def ensure_redis(self) -> Redis:
        if self.redis is None:
            self.redis = Redis.from_url(self._settings.redis_url)
            if self._telemetry.usage is None:
                self._telemetry.usage = UsageStore(self.redis, ttl_seconds=self._settings.usage_ttl_seconds)
        return self.redis

    def get(self) -> ChatService:
        if self._service is None:
            settings = self._settings
            self._redaction.bind_store(PlaceholderStore(self.ensure_redis(), ttl_seconds=settings.session_ttl_seconds))
            store = SessionStore(
                self.ensure_redis(),
                ttl_seconds=settings.session_ttl_seconds,
                max_messages=settings.history_max_messages,
            )
            gateways = {
                "accounts": McpToolGateway("accounts", settings.accounts_mcp_url),
                "transactions": McpToolGateway("transactions", settings.transactions_mcp_url),
                "service": McpToolGateway("service", settings.service_mcp_url),
            }
            runner = SubagentRunner(
                gateways,
                model_for=lambda _agent: settings.subagent_model,
                hooks=self._hooks,
                max_turns=settings.subagent_max_turns,
                telemetry=self._telemetry,
            )
            coordinator = Coordinator(anthropic.AsyncAnthropic(), runner, settings, self._hooks, self._telemetry)
            self._service = ChatService(
                store, coordinator, self._hooks, self._telemetry, turn_scope=self._redaction.turn
            )
        return self._service


def create_app(
    settings: Settings | None = None,
    *,
    hooks: ChatHooks | None = None,
    chat_service: ChatService | None = None,
    telemetry: Telemetry | None = None,
    redaction: Redaction | None = None,
) -> FastAPI:
    """Build the app. Tests pass their own ``chat_service``; otherwise it is built lazily from settings.

    PII redaction is always on: by default the hooks redact (``RedactingHooks``) and application logs are masked.
    """
    settings = settings or Settings.from_env()
    telemetry = telemetry or build_telemetry(settings)
    redaction = redaction or build_redaction(settings)
    # Telemetry wraps the redactor, so authorisation events still reach the inner hooks.
    hooks = TelemetryHooks(hooks or RedactingHooks(redaction), telemetry)
    set_default_redaction(redaction)
    install_log_redaction()
    # The Agents SDK would otherwise upload traces (prompts, tool results) to OpenAI.
    set_tracing_disabled(True)
    lazy = _LazyChatService(settings, hooks, redaction, telemetry)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Load the name-recognition model before the first request, and refuse to start if it is missing.
        await asyncio.to_thread(redaction.warm_up)
        yield
        if lazy.redis is not None:
            await lazy.redis.aclose()

    app = FastAPI(title="Banking Agent Demo API", version="0.2.0", lifespan=lifespan)
    app.state.settings = settings

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/auth/login", response_model=LoginResponse)
    async def login(body: LoginRequest, settings: Annotated[Settings, Depends(get_settings)]) -> LoginResponse:
        try:
            customer_id = authenticate(settings, body.username, body.password)
        except AuthError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
        return LoginResponse(
            access_token=issue_token(settings, customer_id),
            expires_in=settings.jwt_ttl_seconds,
            customer_id=customer_id,
        )

    @app.post("/chat", response_model=ChatResponse)
    async def chat(body: ChatRequest, customer_id: CurrentCustomer, request: Request) -> ChatResponse:
        service = chat_service or lazy.get()
        try:
            result = await service.chat(customer_id, body.session_id, body.message)
        except SessionAccessError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "That session is not available to you.") from exc
        except SessionBusyError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        except anthropic.AuthenticationError as exc:
            detail = "ANTHROPIC_API_KEY is missing or invalid."
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail) from exc
        except RedisError as exc:
            log.warning("Session store unavailable: %s", type(exc).__name__)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "The session store is unavailable.") from exc
        except TypeError as exc:
            # The Anthropic SDK raises TypeError when no credentials are configured at all.
            if "authentication method" not in str(exc):
                raise
            detail = "ANTHROPIC_API_KEY is not set."
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail) from exc
        except anthropic.APIError as exc:
            log.warning("Anthropic request failed: %s", type(exc).__name__)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The language model service failed.") from exc
        return _response(result)

    @app.get("/usage", response_model=UsageResponse)
    async def usage(
        customer_id: CurrentCustomer,
        session_id: Annotated[str | None, Query(pattern=SESSION_ID_PATTERN)] = None,
    ) -> UsageResponse:
        """Tokens and cost per session, for the signed-in customer's own sessions only."""
        if telemetry.usage is None and chat_service is None:
            lazy.ensure_redis()
        if telemetry.usage is None:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Usage tracking is unavailable.")
        try:
            sessions = await telemetry.usage.for_customer(customer_id, session_id)
        except RedisError as exc:
            log.warning("Usage store unavailable: %s", type(exc).__name__)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "The usage store is unavailable.") from exc
        if session_id is not None and not sessions:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No usage recorded for that session.")
        prices = telemetry.prices
        return UsageResponse(
            sessions=sessions,
            total=total_of(sessions),
            pricing=PricingInfo(version=prices.version, as_of=prices.as_of, currency=prices.currency),
        )

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(telemetry.metrics.render(), media_type=METRICS_CONTENT_TYPE)

    return app


app = create_app()
