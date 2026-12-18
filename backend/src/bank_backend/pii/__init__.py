"""PII redaction: Presidio (or a regex fallback) behind stable, reversible per-session placeholders."""

from __future__ import annotations

from bank_backend.config import Settings
from bank_backend.pii.detection import Detector, PresidioDetector, RegexDetector, Span, build_detector
from bank_backend.pii.hooks import RedactingHooks
from bank_backend.pii.log_filter import install_log_redaction
from bank_backend.pii.mapping import PlaceholderMap, PlaceholderStore, SessionBusyError
from bank_backend.pii.redaction import (
    Redaction,
    Redactor,
    redact_data_for_telemetry,
    redact_for_telemetry,
    set_default_redaction,
)


def build_redaction(settings: Settings) -> Redaction:
    """The redaction service the settings describe (the Redis store is attached later, once Redis is in use)."""
    detector = build_detector(settings.pii_engine, spacy_model=settings.pii_spacy_model)
    return Redaction(detector, restore_on_return=settings.pii_restore_on_return)


__all__ = [
    "Detector",
    "PlaceholderMap",
    "PlaceholderStore",
    "PresidioDetector",
    "RedactingHooks",
    "Redaction",
    "Redactor",
    "RegexDetector",
    "SessionBusyError",
    "Span",
    "build_detector",
    "build_redaction",
    "install_log_redaction",
    "redact_data_for_telemetry",
    "redact_for_telemetry",
    "set_default_redaction",
]
