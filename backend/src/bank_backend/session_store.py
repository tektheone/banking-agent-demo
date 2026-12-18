"""Redis session store: per-session conversation history and shared inter-agent state.

Keys, all expiring ``ttl_seconds`` after the session's last turn:

- ``chat:session:<id>:owner``   customer_id the session belongs to
- ``chat:session:<id>:history`` list of JSON ``{"role", "content"}`` messages, oldest first
- ``chat:session:<id>:state``   JSON ``SharedState``

A session is bound to the customer who first used it. Any other customer gets
``SessionAccessError`` (the API answers 403), so one customer can never read or
extend another customer's history or shared state.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field
from redis.asyncio import Redis

SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"
_SESSION_ID_RE = re.compile(SESSION_ID_PATTERN)


class SessionAccessError(Exception):
    """The session belongs to another customer, or the id is malformed."""


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class AccountRef(BaseModel):
    account_id: str
    account_type: str | None = None
    nickname: str | None = None
    account_number_last4: str | None = None


class SharedState(BaseModel):
    """State the coordinator writes and every sub-agent can read within one session.

    It lets a follow-up like "and my savings?" or "show that account's transactions"
    resolve against what an earlier turn, or another agent, already found.
    """

    known_accounts: list[AccountRef] = Field(default_factory=list)
    last_account_id: str | None = None
    last_card_id: str | None = None
    last_ticket_id: str | None = None
    last_agents: list[str] = Field(default_factory=list)


class SessionStore:
    def __init__(self, redis: Redis, *, ttl_seconds: int, max_messages: int = 20) -> None:
        self._redis = redis
        self._ttl = ttl_seconds
        # Keep whole user/assistant pairs so history always starts with a user message.
        self._max_messages = max(2, max_messages - max_messages % 2)

    @staticmethod
    def _key(session_id: str, part: str) -> str:
        return f"chat:session:{session_id}:{part}"

    async def claim(self, session_id: str, customer_id: str) -> None:
        """Bind a new session to the customer, or check an existing one belongs to them."""
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise SessionAccessError("Malformed session id.")
        owner_key = self._key(session_id, "owner")
        if await self._redis.set(owner_key, customer_id, nx=True, ex=self._ttl):
            return
        owner = await self._redis.get(owner_key)
        if isinstance(owner, bytes):
            owner = owner.decode()
        if owner != customer_id:
            raise SessionAccessError("Session belongs to another customer.")
        await self._redis.expire(owner_key, self._ttl)

    async def history(self, session_id: str) -> list[ChatMessage]:
        raw = await self._redis.lrange(self._key(session_id, "history"), 0, -1)
        return [ChatMessage.model_validate_json(item) for item in raw]

    async def shared_state(self, session_id: str) -> SharedState:
        raw = await self._redis.get(self._key(session_id, "state"))
        return SharedState.model_validate_json(raw) if raw else SharedState()

    async def save_turn(
        self, session_id: str, customer_id: str, user_text: str, answer: str, state: SharedState
    ) -> None:
        await self.claim(session_id, customer_id)
        history_key = self._key(session_id, "history")
        state_key = self._key(session_id, "state")
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.rpush(
                history_key,
                ChatMessage(role="user", content=user_text).model_dump_json(),
                ChatMessage(role="assistant", content=answer).model_dump_json(),
            )
            pipe.ltrim(history_key, -self._max_messages, -1)
            pipe.set(state_key, state.model_dump_json(), ex=self._ttl)
            pipe.expire(history_key, self._ttl)
            await pipe.execute()
