"""Per-session token and cost totals in Redis, behind ``GET /usage``.

Keys, expiring ``ttl_seconds`` after the last write:

- ``bank:usage:session:<session_id>``    hash: ``owner`` plus ``<agent>|<model>|<field>`` counters
- ``bank:usage:customer:<customer_id>``  set of the session ids that customer has used

A customer can only read sessions in their own set whose ``owner`` is them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from pydantic import BaseModel
from redis.asyncio import Redis

log = logging.getLogger(__name__)

_NANO = 1_000_000_000
_FIELDS = ("in", "out", "cost_nano", "calls", "unpriced")


@dataclass(frozen=True)
class UsageRow:
    """One LLM call's usage."""

    agent: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_nano_usd: int
    priced: bool


class AgentModelUsage(BaseModel):
    agent: str
    model: str
    llm_calls: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float


class SessionUsage(BaseModel):
    session_id: str
    llm_calls: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float
    unpriced_llm_calls: int
    by_agent_model: list[AgentModelUsage]


class PricingInfo(BaseModel):
    version: str
    as_of: str
    currency: str


class UsageResponse(BaseModel):
    sessions: list[SessionUsage]
    total: SessionUsage | None = None
    pricing: PricingInfo


class UsageStore:
    def __init__(self, redis: Redis, *, ttl_seconds: int) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    @staticmethod
    def _session_key(session_id: str) -> str:
        return f"bank:usage:session:{session_id}"

    @staticmethod
    def _customer_key(customer_id: str) -> str:
        return f"bank:usage:customer:{customer_id}"

    async def add(self, customer_id: str, session_id: str, rows: list[UsageRow]) -> None:
        if not rows:
            return
        key = self._session_key(session_id)
        await self._redis.hsetnx(key, "owner", customer_id)
        owner = await self._redis.hget(key, "owner")
        if isinstance(owner, bytes):
            owner = owner.decode()
        if owner != customer_id:  # the session store already prevents this; never merge two customers' usage
            log.warning("Usage for a session owned by another customer was dropped.")
            return
        async with self._redis.pipeline(transaction=True) as pipe:
            for row in rows:
                prefix = f"{row.agent}|{row.model}|"
                pipe.hincrby(key, prefix + "in", row.input_tokens)
                pipe.hincrby(key, prefix + "out", row.output_tokens)
                pipe.hincrby(key, prefix + "cost_nano", row.cost_nano_usd)
                pipe.hincrby(key, prefix + "calls", 1)
                pipe.hincrby(key, prefix + "unpriced", 0 if row.priced else 1)
            pipe.sadd(self._customer_key(customer_id), session_id)
            pipe.expire(key, self._ttl)
            pipe.expire(self._customer_key(customer_id), self._ttl)
            await pipe.execute()

    async def for_customer(self, customer_id: str, session_id: str | None = None) -> list[SessionUsage]:
        """Usage for the customer's own sessions (or just one of them). Other customers' sessions never appear."""
        raw_ids = await self._redis.smembers(self._customer_key(customer_id))
        ids = sorted(i.decode() if isinstance(i, bytes) else i for i in raw_ids)
        if session_id is not None:
            ids = [i for i in ids if i == session_id]
        sessions: list[SessionUsage] = []
        for sid in ids:
            fields = {
                (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
                for k, v in (await self._redis.hgetall(self._session_key(sid))).items()
            }
            if fields.get("owner") != customer_id:
                continue
            sessions.append(_summarise(sid, fields))
        return sessions


def _summarise(session_id: str, fields: dict[str, str]) -> SessionUsage:
    grouped: dict[tuple[str, str], dict[str, int]] = {}
    for name, value in fields.items():
        if name == "owner":
            continue
        agent, model, field = name.split("|", 2)
        if field in _FIELDS:
            grouped.setdefault((agent, model), {})[field] = int(value)
    rows = [
        AgentModelUsage(
            agent=agent,
            model=model,
            llm_calls=v.get("calls", 0),
            input_tokens=v.get("in", 0),
            output_tokens=v.get("out", 0),
            total_tokens=v.get("in", 0) + v.get("out", 0),
            cost_usd=v.get("cost_nano", 0) / _NANO,
        )
        for (agent, model), v in sorted(grouped.items())
    ]
    return SessionUsage(
        session_id=session_id,
        llm_calls=sum(r.llm_calls for r in rows),
        input_tokens=sum(r.input_tokens for r in rows),
        output_tokens=sum(r.output_tokens for r in rows),
        total_tokens=sum(r.total_tokens for r in rows),
        cost_usd=sum(v.get("cost_nano", 0) for v in grouped.values()) / _NANO,
        unpriced_llm_calls=sum(v.get("unpriced", 0) for v in grouped.values()),
        by_agent_model=rows,
    )


def total_of(sessions: list[SessionUsage]) -> SessionUsage:
    return SessionUsage(
        session_id="*",
        llm_calls=sum(s.llm_calls for s in sessions),
        input_tokens=sum(s.input_tokens for s in sessions),
        output_tokens=sum(s.output_tokens for s in sessions),
        total_tokens=sum(s.total_tokens for s in sessions),
        cost_usd=round(sum(s.cost_usd for s in sessions), 9),
        unpriced_llm_calls=sum(s.unpriced_llm_calls for s in sessions),
        by_agent_model=[],
    )
