"""FastAPI application: health check, mock login and the chat endpoint."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import anthropic
from agents import set_tracing_disabled
from fastapi import Depends, FastAPI, HTTPException, Request, status
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

from bank_backend.auth import AuthError, CurrentCustomer, authenticate, get_settings, issue_token
from bank_backend.chat import ChatResult, ChatService
from bank_backend.config import Settings
from bank_backend.coordinator import Coordinator
from bank_backend.hooks import ChatHooks, NoopHooks
from bank_backend.mcp_gateway import McpToolGateway
from bank_backend.session_store import SESSION_ID_PATTERN, SessionAccessError, SessionStore
from bank_backend.subagents import SubagentRunner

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

    def __init__(self, settings: Settings, hooks: ChatHooks) -> None:
        self._settings = settings
        self._hooks = hooks
        self._service: ChatService | None = None
        self.redis: Redis | None = None

    def get(self) -> ChatService:
        if self._service is None:
            settings = self._settings
            self.redis = Redis.from_url(settings.redis_url)
            store = SessionStore(
                self.redis, ttl_seconds=settings.session_ttl_seconds, max_messages=settings.history_max_messages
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
            )
            coordinator = Coordinator(anthropic.AsyncAnthropic(), runner, settings, self._hooks)
            self._service = ChatService(store, coordinator, self._hooks)
        return self._service


def create_app(
    settings: Settings | None = None,
    *,
    hooks: ChatHooks | None = None,
    chat_service: ChatService | None = None,
) -> FastAPI:
    """Build the app. Tests pass their own ``chat_service``; otherwise it is built lazily from settings."""
    settings = settings or Settings.from_env()
    hooks = hooks or NoopHooks()
    # The Agents SDK would otherwise upload traces (prompts, tool results) to OpenAI.
    set_tracing_disabled(True)
    lazy = _LazyChatService(settings, hooks)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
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

    return app


app = create_app()
