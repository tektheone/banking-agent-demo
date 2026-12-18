"""The single place telemetry text passes through before it is attached to a span.

``redact_for_telemetry`` is deliberately a pass-through for now: the PII phase fills
it in. Everything that puts free text on a span (prompts, completions, tool
arguments, the customer's message, the answer) goes through ``Telemetry.text``,
which calls this function, so there is exactly one hook to implement.
"""

from __future__ import annotations


def redact_for_telemetry(text: str) -> str:
    return text
