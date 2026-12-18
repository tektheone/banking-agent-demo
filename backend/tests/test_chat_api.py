from __future__ import annotations

import httpx
import pytest
from agents.testing import ScriptedModel, assistant_message, function_call
from bank_backend.main import create_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def api(make_chat_service, make_anthropic, claude, settings):
    anthropic_client = make_anthropic(
        claude.call(claude.tool_use("tu_1", "ask_accounts_agent", request="List my accounts.")),
        claude.final("You have three accounts."),
    )
    accounts = ScriptedModel([[function_call("list_accounts", {}, call_id="c1")], [assistant_message("3 accounts.")]])
    app = create_app(settings, chat_service=make_chat_service(anthropic_client, accounts=accounts))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_login_then_chat_returns_the_answer_and_the_agents_and_tools_called(api, settings) -> None:
    async with api as client:
        login = await client.post("/auth/login", json={"username": "avery", "password": settings.demo_password})
        token = login.json()["access_token"]
        response = await client.post(
            "/chat",
            json={"session_id": "session-0001", "message": "What accounts do I have?"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "session_id": "session-0001",
        "answer": "You have three accounts.",
        "agents": [
            {
                "agent": "accounts",
                "request": "List my accounts.",
                "ok": True,
                "tools": [{"tool": "list_accounts", "arguments": {}, "ok": True}],
            }
        ],
    }


@pytest.mark.parametrize(
    "body",
    [
        {"session_id": "short", "message": "hi"},
        {"session_id": "session-0001", "message": ""},
        {"session_id": "session-0001", "message": "x" * 4001},
        {"message": "hi"},
    ],
)
async def test_invalid_chat_requests_are_rejected(api, token_for, body) -> None:
    async with api as client:
        response = await client.post("/chat", json=body, headers={"Authorization": f"Bearer {token_for('cust_001')}"})
    assert response.status_code == 422


async def test_a_redis_outage_is_a_503_not_a_crash(
    make_anthropic, make_chat_service, token_for, settings, redis
) -> None:
    class BrokenStore:
        async def claim(self, *_: object) -> None:
            from redis.exceptions import ConnectionError as RedisConnectionError

            raise RedisConnectionError("down")

    service = make_chat_service(make_anthropic())
    service._store = BrokenStore()
    app = create_app(settings, chat_service=service)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/chat",
            json={"session_id": "session-0001", "message": "hi"},
            headers={"Authorization": f"Bearer {token_for('cust_001')}"},
        )
    assert response.status_code == 503
