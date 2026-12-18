"""One chat turn: session lookup, coordinator run, history and shared-state update."""

from __future__ import annotations

from dataclasses import dataclass

from bank_backend.authorization import entitlements_for
from bank_backend.coordinator import AgentCall, Coordinator
from bank_backend.hooks import ChatHooks
from bank_backend.mcp_gateway import CustomerScope
from bank_backend.session_store import SessionStore
from bank_backend.telemetry import NULL_TELEMETRY, Telemetry


@dataclass
class ChatResult:
    session_id: str
    answer: str
    agent_calls: list[AgentCall]


class ChatService:
    def __init__(
        self, store: SessionStore, coordinator: Coordinator, hooks: ChatHooks, telemetry: Telemetry = NULL_TELEMETRY
    ) -> None:
        self._store = store
        self._coordinator = coordinator
        self._hooks = hooks
        self._telemetry = telemetry

    async def chat(self, customer_id: str, session_id: str, message: str) -> ChatResult:
        """Run one turn for an authenticated customer.

        Raises ``SessionAccessError`` if the session belongs to someone else.
        """
        scope = CustomerScope(customer_id=customer_id, session_id=session_id)
        async with self._telemetry.chat_request(scope, message) as request_span:
            await self._store.claim(session_id, customer_id)
            history = await self._store.history(session_id)
            state = await self._store.shared_state(session_id)
            user_text = self._hooks.filter_text(message, stage="user_input", agent="api")
            result = await self._coordinator.handle(scope, entitlements_for(customer_id), history, user_text, state)
            answer = self._hooks.filter_text(result.answer, stage="final_answer", agent="coordinator")
            await self._store.save_turn(session_id, customer_id, user_text, answer, result.state)
            request_span.set_answer(answer)
            return ChatResult(session_id, answer, result.agent_calls)
