"""One in-memory span exporter for the whole test session, behind the real redacting processor."""
from __future__ import annotations

import json
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from navigator.telemetry import RedactingProcessor

EXPORTER = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(RedactingProcessor(SimpleSpanProcessor(EXPORTER)))
trace.set_tracer_provider(_provider)


def exported() -> list[ReadableSpan]:
    return list(EXPORTER.get_finished_spans())


def dump(spans: list[ReadableSpan]) -> str:
    """Everything an exporter would see, as text (names, attributes, events, status)."""
    out: list[Any] = []
    for s in spans:
        out.append([s.name, dict(s.attributes or {}), [(e.name, dict(e.attributes or {})) for e in s.events],
                    s.status.description])
    return json.dumps(out, default=str)
