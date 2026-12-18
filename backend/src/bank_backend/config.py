"""Backend settings, read from the environment once at startup."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

DEFAULT_COORDINATOR_MODEL = "claude-sonnet-5-5"
DEFAULT_SUBAGENT_MODEL = "gpt-5.1-codex"
DEFAULT_DEMO_PASSWORD = "demo-password"


def _int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = int(raw)
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}, got {value}")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    return raw.strip() if raw and raw.strip() else default


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false, got {raw!r}")


@dataclass(frozen=True)
class Settings:
    jwt_secret: str = field(repr=False)
    jwt_ttl_seconds: int = 900
    demo_password: str = field(default=DEFAULT_DEMO_PASSWORD, repr=False)
    redis_url: str = "redis://localhost:6379/0"
    session_ttl_seconds: int = 3600
    history_max_messages: int = 20
    coordinator_model: str = DEFAULT_COORDINATOR_MODEL
    coordinator_effort: str = "medium"
    coordinator_max_steps: int = 6
    subagent_model: str = DEFAULT_SUBAGENT_MODEL
    subagent_max_turns: int = 6
    accounts_mcp_url: str = "http://127.0.0.1:8101/mcp"
    transactions_mcp_url: str = "http://127.0.0.1:8102/mcp"
    service_mcp_url: str = "http://127.0.0.1:8103/mcp"
    # Observability. Traces are exported over OTLP only when telemetry_enabled; metrics, cost tracking and
    # /usage always work. The OTLP endpoint and headers come from the standard OTEL_EXPORTER_OTLP_* variables.
    telemetry_enabled: bool = False
    telemetry_max_content_chars: int = 8000
    model_prices_file: str | None = None
    usage_ttl_seconds: int = 604800
    # PII redaction: "presidio" (Presidio + spaCy) or "regex" (deterministic, no model; used by the tests).
    pii_engine: str = "presidio"
    pii_spacy_model: str = "en_core_web_sm"
    # Put the real values back into the answer returned to the signed-in customer.
    pii_restore_on_return: bool = True

    @classmethod
    def from_env(cls) -> Settings:
        jwt_secret = os.environ.get("JWT_SECRET", "").strip()
        if not jwt_secret:
            # Tokens then stop working when the process restarts, which is fine for a local demo.
            log.warning("JWT_SECRET is not set; using a random per-process secret.")
            jwt_secret = secrets.token_urlsafe(32)
        return cls(
            jwt_secret=jwt_secret,
            jwt_ttl_seconds=_int("JWT_TTL_SECONDS", 900),
            demo_password=_str("DEMO_PASSWORD", DEFAULT_DEMO_PASSWORD),
            redis_url=_str("REDIS_URL", "redis://localhost:6379/0"),
            session_ttl_seconds=_int("SESSION_TTL_SECONDS", 3600),
            history_max_messages=_int("SESSION_HISTORY_MAX_MESSAGES", 20, minimum=2),
            coordinator_model=_str("COORDINATOR_MODEL", DEFAULT_COORDINATOR_MODEL),
            coordinator_effort=_str("COORDINATOR_EFFORT", "medium"),
            coordinator_max_steps=_int("COORDINATOR_MAX_STEPS", 6),
            subagent_model=_str("SUBAGENT_MODEL", DEFAULT_SUBAGENT_MODEL),
            subagent_max_turns=_int("SUBAGENT_MAX_TURNS", 6),
            accounts_mcp_url=_str("ACCOUNTS_MCP_URL", "http://127.0.0.1:8101/mcp"),
            transactions_mcp_url=_str("TRANSACTIONS_MCP_URL", "http://127.0.0.1:8102/mcp"),
            service_mcp_url=_str("SERVICE_MCP_URL", "http://127.0.0.1:8103/mcp"),
            telemetry_enabled=_bool("TELEMETRY_ENABLED", False),
            telemetry_max_content_chars=_int("TELEMETRY_MAX_CONTENT_CHARS", 8000, minimum=100),
            model_prices_file=os.environ.get("MODEL_PRICES_FILE", "").strip() or None,
            usage_ttl_seconds=_int("USAGE_TTL_SECONDS", 604800),
            pii_engine=_str("PII_ENGINE", "presidio").lower(),
            pii_spacy_model=_str("PII_SPACY_MODEL", "en_core_web_sm"),
            pii_restore_on_return=_bool("PII_RESTORE_ON_RETURN", True),
        )
