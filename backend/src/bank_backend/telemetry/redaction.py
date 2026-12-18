"""The single place telemetry text passes through before it is attached to a span.

Everything that puts free text on a span (prompts, completions, tool arguments, the customer's message,
the answer) goes through ``Telemetry.text``, which calls this function. It delegates to the PII package.
"""

from __future__ import annotations

from bank_backend.pii import redact_for_telemetry as _redact


def redact_for_telemetry(text: str) -> str:
    return _redact(text)
