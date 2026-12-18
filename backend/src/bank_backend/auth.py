"""Mock login: demo usernames, a fixed demo password and short-lived signed JWTs.

There is no real identity provider. ``POST /auth/login`` checks a seeded demo
customer's username and the shared demo password, then issues an HS256 JWT whose
subject is the customer_id. Every authenticated route takes the customer_id from
that verified token, never from the request body or from a model.
"""

from __future__ import annotations

import hmac
import time
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from bank_backend.config import Settings

ALGORITHM = "HS256"
ISSUER = "banking-agent-demo"

# Usernames for the customers seeded in infra/db (a test checks they match the seed).
DEMO_USERS: dict[str, str] = {
    "avery": "cust_001",
    "jordan": "cust_002",
    "riley": "cust_003",
    "morgan": "cust_004",
    "casey": "cust_005",
}


class AuthError(Exception):
    """Login failed or a token is invalid; the message is safe to show."""


def authenticate(settings: Settings, username: str, password: str) -> str:
    """Return the customer_id for valid demo credentials."""
    customer_id = DEMO_USERS.get(username.strip().lower())
    password_ok = hmac.compare_digest(password.encode(), settings.demo_password.encode())
    if customer_id is None or not password_ok:
        raise AuthError("Invalid username or password.")
    return customer_id


def issue_token(settings: Settings, customer_id: str, *, now: float | None = None) -> str:
    issued = int(now if now is not None else time.time())
    claims = {"sub": customer_id, "iss": ISSUER, "iat": issued, "exp": issued + settings.jwt_ttl_seconds}
    return jwt.encode(claims, settings.jwt_secret, algorithm=ALGORITHM)


def verify_token(settings: Settings, token: str) -> str:
    """Return the customer_id the token was issued to."""
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[ALGORITHM],
            issuer=ISSUER,
            options={"require": ["sub", "exp", "iat", "iss"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("Token expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthError("Invalid token.") from exc
    customer_id = claims["sub"]
    if customer_id not in DEMO_USERS.values():
        raise AuthError("Invalid token.")
    return customer_id


_bearer = HTTPBearer(auto_error=False)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


async def current_customer(
    settings: Annotated[Settings, Depends(get_settings)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    """FastAPI dependency: the authenticated customer_id from a valid bearer JWT."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Missing bearer token.", headers={"WWW-Authenticate": "Bearer"}
        )
    try:
        return verify_token(settings, credentials.credentials)
    except AuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc


CurrentCustomer = Annotated[str, Depends(current_customer)]
