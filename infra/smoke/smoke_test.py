"""Smoke test for the edge layer, run against a live `docker compose` stack (see `make smoke`).

Needs only the Python standard library. It checks that:
  * the gateway serves the built UI with security headers,
  * /api/chat without a bearer token is rejected at the gateway,
  * a SQL-injection-looking request is blocked by the WAF, while a normal one passes through,
  * login followed by chat reaches the backend (with the fake model from docker-compose.smoke.yml),
  * the backend is not published on the host,
  * the per-IP rate limit on /api/auth/login answers 429 after its threshold.

The rate-limit check runs last because it uses up the login allowance for about a minute; wait that long
before running the script a second time against the same stack.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import urllib.parse
import uuid
from dataclasses import dataclass

BASE_URL = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8080")
USERNAME = os.environ.get("SMOKE_USERNAME", "avery")
PASSWORD = os.environ.get("SMOKE_PASSWORD", "demo-password")
BACKEND_PORT = int(os.environ.get("SMOKE_BACKEND_PORT", "8000"))
USER_AGENT = "bank-demo-smoke/1.0"
EXPECTED_ANSWER = "Smoke test reply"
MAX_LOGIN_ATTEMPTS = 40


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    body: str

    def json(self) -> dict:
        return json.loads(self.body)


def request(method: str, path: str, body: dict | None = None, headers: dict[str, str] | None = None) -> Reply:
    parts = urllib.parse.urlsplit(BASE_URL)
    connection = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=30)
    all_headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        all_headers["Content-Type"] = "application/json"
    try:
        connection.request(method, path, body=payload, headers=all_headers)
        response = connection.getresponse()
        text = response.read().decode(errors="replace")
        return Reply(response.status, {k.lower(): v for k, v in response.getheaders()}, text)
    finally:
        connection.close()


failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def check_gateway_serves_the_ui() -> None:
    health = request("GET", "/healthz")
    check("gateway /healthz answers 200", health.status == 200, f"got {health.status}")
    page = request("GET", "/", headers={"Accept": "text/html"})
    check("gateway serves the built UI", page.status == 200 and 'id="root"' in page.body, f"got {page.status}")
    for header in ("content-security-policy", "x-content-type-options", "x-frame-options", "referrer-policy"):
        check(f"security header {header} is set", header in page.headers)
    docs = request("GET", "/api/openapi.json")
    check("backend docs are not exposed through /api", docs.status == 404, f"got {docs.status}")


def check_bearer_required() -> None:
    reply = request("POST", "/api/chat", {"session_id": "smoke-session-0001", "message": "hello"})
    check("POST /api/chat without a bearer token is rejected with 401", reply.status == 401, f"got {reply.status}")
    check("the 401 names the Bearer scheme", reply.headers.get("www-authenticate") == "Bearer")


def check_waf() -> None:
    clean = request("GET", "/api/healthz")
    check("a normal request passes the WAF and reaches the backend", clean.status == 200, f"got {clean.status}")
    attack = urllib.parse.quote("1' UNION SELECT NULL,username,password FROM users--")
    # /api/auth/login is proxied to the WAF (the gateway 404s unknown /api routes itself), and a valid
    # login body means only the WAF can answer 403; the backend alone would answer 200 or 401.
    blocked = request("POST", f"/api/auth/login?id={attack}", {"username": USERNAME, "password": PASSWORD})
    check("a SQL-injection-looking request is blocked by the WAF (403)", blocked.status == 403, f"got {blocked.status}")


def check_login_then_chat() -> None:
    login = request("POST", "/api/auth/login", {"username": USERNAME, "password": PASSWORD})
    check("login returns a token", login.status == 200 and "access_token" in login.body, f"got {login.status}")
    if login.status != 200:
        return
    token = login.json()["access_token"]
    session_id = f"smoke-{uuid.uuid4().hex[:16]}"
    chat = request(
        "POST",
        "/api/chat",
        {"session_id": session_id, "message": "What accounts do I have?"},
        {"Authorization": f"Bearer {token}"},
    )
    check("chat with the token returns 200", chat.status == 200, f"got {chat.status}: {chat.body[:200]}")
    if chat.status == 200:
        answer = chat.json()
        check("the answer comes from the (fake) model via the coordinator", EXPECTED_ANSWER in answer["answer"])
        check(
            "the response carries the session id and the agents list",
            answer["session_id"] == session_id and isinstance(answer["agents"], list),
        )
    bad = request(
        "POST", "/api/chat", {"session_id": session_id, "message": "hi"}, {"Authorization": "Bearer not-a-jwt"}
    )
    check(
        "a token the gateway lets through is still rejected by the backend (401)",
        bad.status == 401,
        f"got {bad.status}",
    )


def check_backend_not_published() -> None:
    try:
        socket.create_connection(("127.0.0.1", BACKEND_PORT), timeout=2).close()
        reachable = True
    except OSError:
        reachable = False
    check(f"the backend is not reachable on 127.0.0.1:{BACKEND_PORT}", not reachable, "something is listening there")


def check_rate_limit() -> None:
    statuses: list[int] = []
    for _ in range(MAX_LOGIN_ATTEMPTS):
        statuses.append(request("POST", "/api/auth/login", {"username": USERNAME, "password": "wrong-password"}).status)
        if statuses[-1] == 429:
            break
    first_429 = statuses.index(429) if 429 in statuses else None
    check("the login rate limit answers 429", first_429 is not None, f"statuses: {statuses}")
    check(
        "requests below the threshold are still served",
        first_429 is not None and first_429 > 0 and all(s == 401 for s in statuses[:first_429]),
        f"statuses: {statuses}",
    )
    if first_429 is not None:
        print(f"      429 after {first_429} login attempts")


def main() -> int:
    print(f"Smoke test against {BASE_URL}")
    try:
        check_gateway_serves_the_ui()
    except OSError as error:
        print(f"FAIL  cannot reach the gateway at {BASE_URL}: {error}")
        return 1
    check_bearer_required()
    check_waf()
    check_login_then_chat()
    check_backend_not_published()
    check_rate_limit()
    if failures:
        print(f"\n{len(failures)} check(s) failed.")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
