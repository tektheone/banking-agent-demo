from __future__ import annotations

import time

import pytest
from bank_backend.auth import DEMO_USERS, AuthError, authenticate, issue_token, verify_token
from bank_backend.config import Settings
from bank_backend.main import create_app
from fastapi.testclient import TestClient


def test_demo_users_match_the_seeded_customers(admin_query) -> None:
    seeded = {row["customer_id"] for row in admin_query("SELECT customer_id FROM customers")}
    assert set(DEMO_USERS.values()) == seeded


def test_authenticate_accepts_demo_credentials_case_insensitively(settings: Settings) -> None:
    assert authenticate(settings, "Avery", settings.demo_password) == "cust_001"


@pytest.mark.parametrize(("username", "password"), [("avery", "wrong"), ("nobody", "demo-password"), ("", "")])
def test_authenticate_rejects_bad_credentials(settings: Settings, username: str, password: str) -> None:
    with pytest.raises(AuthError):
        authenticate(settings, username, password)


def test_token_round_trip(settings: Settings) -> None:
    assert verify_token(settings, issue_token(settings, "cust_003")) == "cust_003"


def test_expired_token_is_rejected(settings: Settings) -> None:
    token = issue_token(settings, "cust_001", now=time.time() - settings.jwt_ttl_seconds - 60)
    with pytest.raises(AuthError, match="expired"):
        verify_token(settings, token)


def test_token_signed_with_another_secret_is_rejected(settings: Settings) -> None:
    other = Settings(jwt_secret="a-different-secret-a-different-secret")
    with pytest.raises(AuthError):
        verify_token(settings, issue_token(other, "cust_001"))


def test_token_for_unknown_customer_is_rejected(settings: Settings) -> None:
    with pytest.raises(AuthError):
        verify_token(settings, issue_token(settings, "cust_999"))


@pytest.fixture
def client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


def test_login_returns_a_token_for_the_customer(client: TestClient, settings: Settings) -> None:
    response = client.post("/auth/login", json={"username": "riley", "password": settings.demo_password})
    assert response.status_code == 200
    body = response.json()
    assert body["customer_id"] == "cust_003"
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == settings.jwt_ttl_seconds
    assert verify_token(settings, body["access_token"]) == "cust_003"


def test_login_rejects_a_wrong_password(client: TestClient) -> None:
    response = client.post("/auth/login", json={"username": "riley", "password": "nope"})
    assert response.status_code == 401
    assert "access_token" not in response.text


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer not-a-token"}, {"Authorization": "Basic abc"}])
def test_chat_requires_a_valid_bearer_token(client: TestClient, headers: dict[str, str]) -> None:
    response = client.post("/chat", json={"session_id": "session-0001", "message": "hi"}, headers=headers)
    assert response.status_code == 401
