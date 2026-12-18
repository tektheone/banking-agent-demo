"""Build the process's ``Telemetry`` from settings; export traces over OTLP when enabled."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from bank_backend.telemetry.core import TRACER_NAME, Telemetry
from bank_backend.telemetry.pricing import load_price_table

if TYPE_CHECKING:
    from bank_backend.config import Settings

log = logging.getLogger(__name__)


def build_telemetry(settings: Settings) -> Telemetry:
    """Metrics, cost tracking and ``/usage`` are always on; traces are exported only if TELEMETRY_ENABLED.

    The OTLP exporter reads the standard ``OTEL_EXPORTER_OTLP_*`` environment variables (endpoint, headers).
    """
    tracer = None
    if settings.telemetry_enabled:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": "bank-backend"}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        tracer = provider.get_tracer(TRACER_NAME)
        log.info("Exporting traces over OTLP.")
    return Telemetry(
        tracer=tracer,
        prices=load_price_table(settings.model_prices_file),
        hash_key=settings.jwt_secret.encode(),
        max_content_chars=settings.telemetry_max_content_chars,
    )
