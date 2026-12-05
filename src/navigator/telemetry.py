"""Tracing (OpenTelemetry) with PHI redaction before export (plan §6.2 L7).

Spans cover graph nodes, outbox messages, tool-gateway calls, LLM calls and payer calls. A trace
backend is a third party (Langfuse Cloud, here), so nothing reaches an exporter until
`RedactingProcessor` has rewritten the span:

- **Attribute allowlist.** Only keys in `ALLOWED` keep their value; anything else becomes
  "[REDACTED]". A new attribute somebody adds later is redacted until it is reviewed and listed.
- **Pattern scrub** on the values that are kept (emails, phone numbers, SSNs, MRN-like ids, titled
  names, ages over 89: the pseudonymiser's patterns).
- **Exceptions** keep their type; the message and stack trace (which can quote data) are dropped.
- Span names and status descriptions are scrubbed the same way.

Export: `NAV_OTEL_EXPORTER` = none (default) | console | otlp. `otlp` sends to Langfuse's OTLP
endpoint when its keys are set (the user's own account), otherwise falls back to none.
"""
from __future__ import annotations

import base64
import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SpanExporter
from opentelemetry.trace import Status, StatusCode

from navigator.phi.pseudonymise import PATTERNS

log = logging.getLogger(__name__)
TRACER = trace.get_tracer("navigator")
REDACTED = "[REDACTED]"
ALLOWED = frozenset({
    "case.id", "case.status", "node", "outbox.topic", "outbox.id", "outbox.attempts", "outbox.result",
    "tool.name", "tool.risk_tier", "policy.decision", "policy.ids", "principal",
    "llm.role", "llm.prompt_version", "llm.model", "llm.cache_hit", "llm.status", "llm.call_id",
    "llm.tokens_in", "llm.tokens_out", "llm.cost_usd",
    "payer.operation", "http.status_code", "error.type", "redaction.count", "node.paused",
})
_EXCEPTION_KEEP = {"exception.type", "exception.escaped"}


def scrub(value: str) -> str:
    for label, pattern in PATTERNS:
        value = pattern.sub(f"[{label}]", value)
    return value


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, (list, tuple)):
        return tuple(_clean(v) for v in value)
    return value


def redact_attributes(attrs: Mapping[str, Any] | None, allowed: frozenset[str] = ALLOWED) -> tuple[dict[str, Any], int]:
    out, n = {}, 0
    for k, v in (attrs or {}).items():
        if k in allowed:
            out[k] = _clean(v)
        else:
            out[k], n = REDACTED, n + 1
    return out, n


def redact_span(span: ReadableSpan) -> ReadableSpan:
    attrs, n = redact_attributes(span.attributes)
    events = []
    for e in span.events:
        if e.name == "exception":
            ev_attrs = {k: v for k, v in (e.attributes or {}).items() if k in _EXCEPTION_KEEP}
        else:
            ev_attrs, m = redact_attributes(e.attributes)
            n += m
        events.append(Event(scrub(e.name), ev_attrs, e.timestamp))
    if n:
        attrs["redaction.count"] = n
    status = Status(span.status.status_code, scrub(span.status.description) if span.status.description else None)
    return ReadableSpan(name=scrub(span.name), context=span.context, parent=span.parent, resource=span.resource,
                        attributes=attrs, events=events, links=span.links, kind=span.kind, status=status,
                        start_time=span.start_time, end_time=span.end_time,
                        instrumentation_scope=span.instrumentation_scope)


class RedactingProcessor(SpanProcessor):
    """Wraps the processor that exports: it only ever receives the redacted copy."""

    def __init__(self, inner: SpanProcessor) -> None:
        self.inner = inner

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        self.inner.on_start(span, parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        self.inner.on_end(redact_span(span))

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


def _exporter(settings: Any) -> SpanExporter | None:
    kind = settings.otel_exporter
    if kind == "console":
        return ConsoleSpanExporter()
    if kind == "otlp":
        pk, sk = settings.langfuse_public_key, settings.langfuse_secret_key
        if pk is None or sk is None:
            log.warning("NAV_OTEL_EXPORTER=otlp but no Langfuse keys are set; tracing stays off")
            return None
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        auth = base64.b64encode(f"{pk.get_secret_value()}:{sk.get_secret_value()}".encode()).decode()
        return OTLPSpanExporter(endpoint=f"{settings.langfuse_host.rstrip('/')}/api/public/otel/v1/traces",
                                headers={"Authorization": f"Basic {auth}"})
    return None


_installed = False


def setup_tracing(settings: Any, service: str) -> bool:
    """Install the provider once per process. Returns whether spans are exported anywhere."""
    global _installed
    exporter = _exporter(settings)
    if exporter is None or _installed:
        return _installed
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(RedactingProcessor(BatchSpanProcessor(exporter)))
    trace.set_tracer_provider(provider)
    _installed = True
    log.info("tracing to %s (redacted)", settings.otel_exporter)
    return True


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[trace.Span]:
    """A span with attributes; None values are skipped. Exceptions are recorded (only the type
    survives redaction) and re-raised. A LangGraph pause (interrupt) is not an error."""
    from langgraph.errors import GraphBubbleUp

    attrs = {k: v for k, v in attributes.items() if v is not None}
    with TRACER.start_as_current_span(name, attributes=attrs, record_exception=False,
                                      set_status_on_exception=False) as s:
        try:
            yield s
        except GraphBubbleUp:
            s.set_attribute("node.paused", True)
            raise
        except Exception as e:
            s.record_exception(e)
            s.set_attribute("error.type", type(e).__name__)
            s.set_status(Status(StatusCode.ERROR, type(e).__name__))
            raise


def set_attrs(s: trace.Span, **attributes: Any) -> None:
    for k, v in attributes.items():
        if v is not None:
            s.set_attribute(k, v if not isinstance(v, Sequence) or isinstance(v, str) else list(v))
