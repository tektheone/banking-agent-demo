"""Per-session placeholder mapping, and where it lives (Redis).

A ``PlaceholderMap`` hands out ``<TYPE_N>`` placeholders: the same value always gets the same placeholder within
a session (``<CARD_1>`` stays ``<CARD_1>`` on every later turn), and ``restore`` turns placeholders back into the
real values. It is loaded from Redis at the start of a turn, used synchronously during the turn, and written back
at the end, with a per-session lock so two concurrent turns can never give one placeholder to two values.

The real values live only in Redis (key ``chat:session:<id>:pii``, same TTL as the rest of the session): that is
the vault, and it is never sent to a model or a log.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast, get_args

from redis.asyncio import Redis

from bank_backend.pii.detection import PII_TYPES, PiiType

_TYPE_ALTERNATION = "|".join(PII_TYPES)
PLACEHOLDER_RE = re.compile(rf"<(?:{_TYPE_ALTERNATION})_\d+>")
_KNOWN_VALUE_MIN_LENGTH = 3


class SessionBusyError(Exception):
    """Another message in the same session is still being processed."""


def normalize(type_: PiiType, value: str) -> str:
    """The identity of a value: formatting differences ("+1-202-555-0101" vs "202 555 0101") map to one key."""
    if type_ in ("CARD", "ACCOUNT", "ROUTING", "SSN"):
        digits = re.sub(r"\D", "", value)
        return digits or value.casefold()
    if type_ == "PHONE":
        digits = re.sub(r"\D", "", value)
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        return digits or value.casefold()
    return " ".join(value.casefold().split()).strip(" .,;:")


class PlaceholderMap:
    def __init__(self) -> None:
        self._by_key: dict[tuple[PiiType, str], str] = {}
        self._by_placeholder: dict[str, tuple[PiiType, str]] = {}
        self._counters: dict[str, int] = {}
        self._known_pattern: re.Pattern[str] | None = None
        self._known_types: dict[str, PiiType] = {}
        self.dirty = False

    def __len__(self) -> int:
        return len(self._by_placeholder)

    def placeholder_for(self, type_: PiiType, value: str) -> str:
        key = (type_, normalize(type_, value))
        existing = self._by_key.get(key)
        if existing is not None:
            return existing
        number = self._counters.get(type_, 0) + 1
        self._counters[type_] = number
        placeholder = f"<{type_}_{number}>"
        self._by_key[key] = placeholder
        self._by_placeholder[placeholder] = (type_, value)
        self._known_pattern = None
        self.dirty = True
        return placeholder

    def restore(self, text: str) -> str:
        """Replace every placeholder this session handed out with its real value; unknown ones stay as they are."""
        if not self._by_placeholder:
            return text
        return PLACEHOLDER_RE.sub(lambda m: self._by_placeholder.get(m.group(0), (None, m.group(0)))[1], text)

    def known_pattern(self) -> tuple[re.Pattern[str], dict[str, PiiType]] | None:
        """A pattern matching every value already mapped (any casing), so later mentions are caught for sure."""
        if self._known_pattern is None:
            values = {
                value: type_
                for type_, value in self._by_placeholder.values()
                if len(value.strip()) >= _KNOWN_VALUE_MIN_LENGTH
            }
            if not values:
                return None
            ordered = sorted(values, key=len, reverse=True)
            self._known_pattern = re.compile(
                r"(?<!\w)(?:" + "|".join(re.escape(v.strip()) for v in ordered) + r")(?!\w)", re.IGNORECASE
            )
            self._known_types = {v.strip().casefold(): t for v, t in values.items()}
        return self._known_pattern, self._known_types

    def to_json(self) -> str:
        items = [[placeholder, type_, value] for placeholder, (type_, value) in self._by_placeholder.items()]
        return json.dumps({"counters": self._counters, "items": items})

    @classmethod
    def from_json(cls, raw: str | bytes) -> PlaceholderMap:
        data = json.loads(raw)
        mapping = cls()
        mapping._counters = {str(k): int(v) for k, v in data.get("counters", {}).items()}
        valid = set(get_args(PiiType))
        for placeholder, type_, value in data.get("items", []):
            if type_ not in valid:
                continue
            kind = cast(PiiType, type_)
            mapping._by_placeholder[placeholder] = (kind, value)
            mapping._by_key[(kind, normalize(kind, value))] = placeholder
        return mapping


class PlaceholderStore:
    """Redis persistence for ``PlaceholderMap``, one per chat session."""

    def __init__(
        self,
        redis: Redis,
        *,
        ttl_seconds: int,
        lock_ttl_seconds: float = 300.0,
        wait_seconds: float = 30.0,
    ) -> None:
        self._redis = redis
        self._ttl = ttl_seconds
        self._lock_ttl_ms = int(lock_ttl_seconds * 1000)
        self._wait = wait_seconds

    @staticmethod
    def _key(session_id: str, part: str = "") -> str:
        return f"chat:session:{session_id}:pii{part}"

    async def load(self, session_id: str) -> PlaceholderMap:
        raw = await self._redis.get(self._key(session_id))
        return PlaceholderMap.from_json(raw) if raw else PlaceholderMap()

    async def save(self, session_id: str, mapping: PlaceholderMap) -> None:
        key = self._key(session_id)
        if mapping.dirty:
            await self._redis.set(key, mapping.to_json(), ex=self._ttl)
            mapping.dirty = False
        else:
            await self._redis.expire(key, self._ttl)

    @asynccontextmanager
    async def exclusive(self, session_id: str) -> AsyncIterator[None]:
        """Hold the session's lock for one turn. Raises ``SessionBusyError`` if it stays taken too long."""
        lock_key = self._key(session_id, ":lock")
        token = secrets.token_hex(16)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._wait
        while not await self._redis.set(lock_key, token, nx=True, px=self._lock_ttl_ms):
            if loop.time() >= deadline:
                raise SessionBusyError("Another message in this session is still being processed.")
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            holder = await self._redis.get(lock_key)
            if isinstance(holder, bytes):
                holder = holder.decode()
            if holder == token:
                await self._redis.delete(lock_key)
