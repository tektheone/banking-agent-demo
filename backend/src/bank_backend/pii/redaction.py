"""Redacting and restoring text for one chat session, and the telemetry-safe variant.

``Redactor`` is the pure part: given a detector and a "what do I write for this value" function, it replaces PII in
plain text or in JSON (where field names like ``card_number`` or ``cardholder_name`` say what a value is, even when
the value alone would be ambiguous). ``Redaction`` is the session-aware service around it:

- ``turn(session_id)`` loads the session's placeholder map from Redis and makes it the current one for everything
  that happens inside the ``async with`` (via a context variable, so the synchronous ``ChatHooks.filter_text`` seam
  needs no extra arguments), then saves it.
- ``redact`` swaps PII for stable placeholders such as ``<CARD_1>``; ``restore`` swaps them back.
- ``redact_for_telemetry`` (module function) is for logs and traces: PII becomes ``[REDACTED:TYPE]``, nothing is
  stored and nothing can be restored.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

from bank_backend.pii.detection import Detector, PiiType, RegexDetector, Span, resolve_overlaps
from bank_backend.pii.mapping import PLACEHOLDER_RE, PlaceholderMap, PlaceholderStore

Replacement = Callable[[PiiType, str], str]

# JSON field names that say what the value is. Everything else in a JSON string goes through the detector.
KEY_TYPES: dict[str, PiiType] = {
    "ssn": "SSN",
    "social_security_number": "SSN",
    "email": "EMAIL",
    "email_address": "EMAIL",
    "phone": "PHONE",
    "phone_number": "PHONE",
    "mobile": "PHONE",
    "card_number": "CARD",
    "pan": "CARD",
    "account_number": "ACCOUNT",
    "routing_number": "ROUTING",
    "full_name": "PERSON",
    "cardholder_name": "PERSON",
    "customer_name": "PERSON",
    "first_name": "PERSON",
    "last_name": "PERSON",
    "street": "ADDRESS",
    "street_address": "ADDRESS",
    "address": "ADDRESS",
}
# Structured fields that hold business names, not people: statistical name recognition would only mislabel them.
NER_SKIP_KEYS = frozenset({"merchant", "name", "nickname", "category", "city", "hours", "services", "product_type"})
_TRAILING_PUNCTUATION = " .,;:"
_KNOWN_VALUE_SCORE = 0.95

_current: ContextVar[PlaceholderMap | None] = ContextVar("pii_placeholder_map", default=None)


def _telemetry_label(type_: PiiType, _value: str) -> str:
    return f"[REDACTED:{type_}]"


class Redactor:
    """Replaces PII in text or JSON text using ``replace(type, value)``; knows nothing about sessions."""

    def __init__(self, detector: Detector) -> None:
        self.detector = detector

    def redact(self, text: str, replace: Replacement, *, known: PlaceholderMap | None = None, ner: bool = True) -> str:
        if text.lstrip()[:1] in ("{", "["):
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, (dict, list)):
                return json.dumps(self._walk(data, None, replace, known, ner), ensure_ascii=False)
        return self._plain(text, replace, known, ner)

    def _walk(self, node: Any, key: str | None, replace: Replacement, known: PlaceholderMap | None, ner: bool) -> Any:
        if isinstance(node, dict):
            return {k: self._walk(v, k, replace, known, ner) for k, v in node.items()}
        if isinstance(node, list):
            return [self._walk(item, key, replace, known, ner) for item in node]
        hint = KEY_TYPES.get(key.lower()) if key else None
        if isinstance(node, bool) or node is None:
            return node
        if isinstance(node, (int, float)):
            return replace(hint, str(node)) if hint else node
        if isinstance(node, str):
            if hint and node.strip() and not PLACEHOLDER_RE.fullmatch(node.strip()):
                return replace(hint, node)
            skip_ner = key is not None and key.lower() in NER_SKIP_KEYS
            return self._plain(node, replace, known, ner and not skip_ner)
        return node

    def _plain(self, text: str, replace: Replacement, known: PlaceholderMap | None, ner: bool) -> str:
        # Placeholders already in the text are left alone (they are not PII, and must not be re-detected).
        parts: list[str] = []
        position = 0
        for match in PLACEHOLDER_RE.finditer(text):
            parts.append(self._segment(text[position : match.start()], replace, known, ner))
            parts.append(match.group(0))
            position = match.end()
        parts.append(self._segment(text[position:], replace, known, ner))
        return "".join(parts)

    def _segment(self, text: str, replace: Replacement, known: PlaceholderMap | None, ner: bool) -> str:
        if not text.strip():
            return text
        spans = self.detector.detect(text, ner=ner)
        if known is not None and (pattern := known.known_pattern()) is not None:
            regex, types = pattern
            spans.extend(
                Span(m.start(), m.end(), types[m.group(0).strip().casefold()], _KNOWN_VALUE_SCORE)
                for m in regex.finditer(text)
                if m.group(0).strip().casefold() in types
            )
        out: list[str] = []
        position = 0
        for span in resolve_overlaps([self._trim(text, s) for s in spans]):
            out.append(text[position : span.start])
            out.append(replace(span.type, text[span.start : span.end]))
            position = span.end
        out.append(text[position:])
        return "".join(out)

    @staticmethod
    def _trim(text: str, span: Span) -> Span:
        end = span.end
        while end > span.start and text[end - 1] in _TRAILING_PUNCTUATION:
            end -= 1
        return Span(span.start, end, span.type, span.score) if end != span.end else span


class Redaction:
    """Session-aware redaction: stable placeholders in, real values back out."""

    def __init__(
        self, detector: Detector, *, restore_on_return: bool = True, store: PlaceholderStore | None = None
    ) -> None:
        self.detector = detector
        self.redactor = Redactor(detector)
        self._regex_redactor = Redactor(RegexDetector())
        self.restore_on_return = restore_on_return
        self._store = store

    def bind_store(self, store: PlaceholderStore) -> None:
        """Attach the Redis-backed store (created lazily, so building the app never needs Redis)."""
        self._store = store

    def warm_up(self) -> None:
        """Load the detector's model now, so the first chat message is not slow and a missing model fails fast."""
        warm = getattr(self.detector, "warm_up", None)
        if warm is not None:
            warm()

    @asynccontextmanager
    async def turn(self, session_id: str) -> AsyncIterator[None]:
        """Scope one chat turn: placeholders handed out inside persist for the session's later turns."""
        if self._store is None:
            mapping = PlaceholderMap()
            token = _current.set(mapping)
            try:
                yield
            finally:
                _current.reset(token)
            return
        async with self._store.exclusive(session_id):
            mapping = await self._store.load(session_id)
            token = _current.set(mapping)
            try:
                yield
            finally:
                _current.reset(token)
                await self._store.save(session_id, mapping)

    def redact(self, text: str) -> str:
        """Replace PII with this session's placeholders. Outside a turn the placeholders cannot be restored."""
        mapping = _current.get()
        if mapping is None:
            mapping = PlaceholderMap()
        return self.redactor.redact(text, mapping.placeholder_for, known=mapping)

    def restore(self, text: str) -> str:
        mapping = _current.get()
        return mapping.restore(text) if mapping is not None else text

    def redact_for_telemetry(self, text: str, *, ner: bool = True) -> str:
        # ner=False means the cheap regex rules only: no model, and no chance of the detector logging while it
        # is itself being called from the logging machinery.
        redactor = self.redactor if ner else self._regex_redactor
        return redactor.redact(text, _telemetry_label, known=_current.get(), ner=ner)


_default: Redaction | None = None
_fallback = Redaction(RegexDetector())


def set_default_redaction(redaction: Redaction | None) -> None:
    """Choose the detector ``redact_for_telemetry`` uses (the app does this at start-up)."""
    global _default
    _default = redaction


def redact_for_telemetry(text: str, *, ner: bool = True) -> str:
    """Mask every PII value in ``text`` so it is safe to put in a log line, trace attribute or metric label.

    Values become ``[REDACTED:CARD]`` and the like. Session placeholders such as ``<CARD_1>`` pass through, since
    they are not PII. Inside a chat turn, values the session has already seen are masked even if the detector
    would not spot them on their own. ``ner=False`` uses the regex rules only (cheap, no model).
    """
    return (_default or _fallback).redact_for_telemetry(str(text), ner=ner)


def redact_data_for_telemetry(value: Any, *, ner: bool = True) -> Any:
    """``redact_for_telemetry`` applied to every string in a dict / list structure (keys are kept)."""
    if isinstance(value, str):
        return redact_for_telemetry(value, ner=ner)
    if isinstance(value, dict):
        return {k: redact_data_for_telemetry(v, ner=ner) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_data_for_telemetry(v, ner=ner) for v in value]
    return value


__all__ = [
    "KEY_TYPES",
    "Redaction",
    "Redactor",
    "redact_data_for_telemetry",
    "redact_for_telemetry",
    "set_default_redaction",
]
