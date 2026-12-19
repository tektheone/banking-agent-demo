"""Keep PII out of application logs.

``install_log_redaction`` wraps the log-record factory, so every record - from any logger, whatever handlers are
attached, including uvicorn's - has its message, arguments, exception text and stack text masked at creation.
It uses the cheap detectors only (no statistical name recognition, no model), plus any value the current chat
session has already seen, so logging stays fast and never loads a model.
"""

from __future__ import annotations

import logging
import traceback
from typing import Any

from bank_backend.pii.redaction import redact_for_telemetry

WITHHELD = "[log message withheld: it could not be redacted]"
_MARKER = "_pii_redacting_factory"
ACCESS_LOGGER = "uvicorn.access"


def _mask(text: str) -> str:
    return redact_for_telemetry(text, ner=False)


def install_log_redaction() -> None:
    """Idempotent; call once at start-up."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, _MARKER, False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        try:
            if record.name == ACCESS_LOGGER and isinstance(record.args, tuple):
                # uvicorn's AccessFormatter unpacks these arguments itself, so keep their shape and mask each one.
                record.args = tuple(_mask(arg) if isinstance(arg, str) else arg for arg in record.args)
                return record
            record.msg = _mask(record.getMessage())
            record.args = None
            if record.exc_info and record.exc_info[0] is not None and not record.exc_text:
                record.exc_text = _mask("".join(traceback.format_exception(*record.exc_info)).rstrip("\n"))
            elif record.exc_text:
                record.exc_text = _mask(record.exc_text)
            if record.stack_info:
                record.stack_info = _mask(record.stack_info)
        except Exception:  # never let a logging problem leak the original text
            record.msg, record.args = WITHHELD, None
            record.exc_info, record.exc_text, record.stack_info = None, None, None
        return record

    setattr(factory, _MARKER, True)
    logging.setLogRecordFactory(factory)
