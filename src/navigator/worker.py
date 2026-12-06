"""Outbox worker: claims events and dispatches them to idempotent handlers.

Each message is processed in its own transaction together with outbox.complete(), so a handler's
side effects and the "done" mark commit atomically. Failures are recorded in a separate transaction.
"""
from __future__ import annotations

import logging
import os
import signal
import socket
import time
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from navigator.audit.chain import AuditRecord, append_standalone, seal
from navigator.config import Settings, get_settings
from navigator.cql_client import CqlClient
from navigator.db import outbox
from navigator.db.session import session_factory
from navigator.errors import InvariantViolation, PermanentError, TransientError, Unavailable
from navigator.fhir.client import FhirClient
from navigator.gateway.policy import default_policy
from navigator.gateway.tools import ToolGateway
from navigator.intake.handler import TOPIC_CASE_CREATED, TOPIC_ORDER_CHANGED, handle_order_changed
from navigator.payer.crd import CrdClient
from navigator.payer.dtr import DtrClient
from navigator.payer.http import CircuitBreaker, PayerHttp
from navigator.payer.pas import PasClient
from navigator.telemetry import setup_tracing, span

log = logging.getLogger("navigator.worker")
Handler = Callable[[Session, dict[str, Any]], object]


COMMIT_TOPICS = ["commit.submit"]  # owned by the Commit Service process, never claimed here


def payer_http(settings: Settings, *, submitter: bool = False) -> PayerHttp:
    """The payer client. Only the Commit Service (`submitter`) gets the payer credential (ADR 0003)."""
    auth = None
    if submitter and settings.payer_auth == "smart":
        from pathlib import Path

        from navigator.payer.smart import SmartBackendAuth, load_key

        key, kid = load_key(Path(settings.payer_smart_key))
        auth = SmartBackendAuth(f"{settings.payer_base_url.rstrip('/')}/fhir", settings.payer_client_id, key, kid,
                                settings.payer_smart_scope)
    return PayerHttp(settings.payer_base_url, settings.http_timeout_seconds,
                     breaker=CircuitBreaker("payer", settings.payer_circuit_threshold,
                                            settings.payer_circuit_cooldown_seconds), auth=auth)


def build_handlers(settings: Settings, ehr: FhirClient,
                   factory: sessionmaker[Session] | None = None) -> dict[str, Handler]:
    """Handlers for the case worker. Unknown topics are retried then dead-lettered, which surfaces
    wiring mistakes instead of silently dropping events."""
    watched = set(settings.watched_service_codes)
    handlers: dict[str, Handler] = {
        TOPIC_ORDER_CHANGED: lambda s, p: handle_order_changed(s, ehr, p, watched),
    }
    if factory is None:
        return handlers
    # Imported here so the intake-only worker (and its tests) don't need LangGraph wired up.
    from navigator.governance import LlmGuard
    from navigator.llm.factory import build_gateway
    from navigator.tracker import handle_inquire
    from navigator.workflow.nodes import TOPIC_CASE_RESUME, TOPIC_PAS_INQUIRE, Deps
    from navigator.workflow.runner import CaseRunner

    payer = payer_http(settings)
    policy = default_policy()
    deps = Deps(factory=factory, settings=settings, ehr=ehr, crd=CrdClient(payer), dtr=DtrClient(payer),
                cql=CqlClient(settings.cql_sidecar_url), gateway=ToolGateway(ehr, policy, factory),
                llm=build_gateway(settings, factory, guard=LlmGuard(factory, policy)))
    runner = CaseRunner(deps, settings.database_url)
    pas = PasClient(payer, settings.payer_submit_timeout_seconds)

    handlers[TOPIC_CASE_CREATED] = lambda s, p: runner.run(uuid.UUID(p["case_id"]), "created")
    handlers[TOPIC_CASE_RESUME] = lambda s, p: runner.run(uuid.UUID(p["case_id"]), str(p.get("reason", "resume")))
    handlers[TOPIC_PAS_INQUIRE] = lambda s, p: handle_inquire(factory, pas, settings, p)
    return handlers


class Worker:
    def __init__(self, factory: sessionmaker[Session], handlers: dict[str, Handler], settings: Settings,
                 worker_id: str | None = None, *, topics: list[str] | None = None,
                 exclude: list[str] | None = None, name: str = "worker") -> None:
        self.factory = factory
        self.handlers = handlers
        self.settings = settings
        self.topics, self.exclude = topics, exclude
        self.worker_id = worker_id or f"{name}:{socket.gethostname()}:{os.getpid()}"
        self._stop = False

    def stop(self, *_: object) -> None:
        self._stop = True

    def run_once(self, batch: int = 10) -> int:
        with self.factory() as s, s.begin():
            claimed = outbox.claim(s, self.worker_id, batch, self.settings.outbox_lease_seconds,
                                   topics=self.topics, exclude=self.exclude)
        for msg in claimed:
            self._process(msg)
        seal(self.factory)  # link newly committed audit rows onto the hash chain
        return len(claimed)

    def _process(self, msg: outbox.Claimed) -> None:
        with span("outbox.process", **{"outbox.topic": msg.topic, "outbox.id": msg.id,
                                        "outbox.attempts": msg.attempts}):
            self._process_traced(msg)

    def _process_traced(self, msg: outbox.Claimed) -> None:
        handler = self.handlers.get(msg.topic)
        try:
            if handler is None:
                raise TransientError(f"no handler registered for topic {msg.topic!r}")
            with self.factory() as s, s.begin():
                result = handler(s, msg.payload)
                outbox.complete(s, msg.id, self.worker_id)
            log.info("processed outbox=%s topic=%s result=%s", msg.id, msg.topic, result)
        except outbox.LeaseLost:
            log.warning("lease lost for outbox=%s; another worker owns it", msg.id)
        except Unavailable as e:  # the dependency is down: park it, don't spend an attempt
            with self.factory() as s, s.begin():
                outbox.park(s, msg, self.worker_id, str(e), e.retry_after_seconds or 30.0)
            log.warning("outbox=%s topic=%s parked (%s down): %s", msg.id, msg.topic, e.dependency, e)
        except (PermanentError, InvariantViolation) as e:
            self._fail(msg, e, permanent=True)
        except TransientError as e:
            self._fail(msg, e, permanent=False, retry_after=e.retry_after_seconds)
        except Exception as e:  # unexpected bug: retry a few times, then dead-letter for a human
            log.exception("unexpected error on outbox=%s", msg.id)
            self._fail(msg, e, permanent=False)

    def _fail(self, msg: outbox.Claimed, exc: Exception, *, permanent: bool,
              retry_after: float | None = None) -> None:
        err = f"{type(exc).__name__}: {exc}"
        with self.factory() as s, s.begin():
            outcome = outbox.fail(s, msg, self.worker_id, err, permanent=permanent,
                                  max_attempts=self.settings.outbox_max_attempts, retry_after=retry_after)
        if outcome == "dead_lettered" or isinstance(exc, InvariantViolation):
            append_standalone(self.factory, AuditRecord(
                actor=f"service:worker:{self.worker_id}", action="outbox.dead_lettered", decision=outcome,
                details={"outbox_id": msg.id, "topic": msg.topic, "error": err[:500], "attempts": msg.attempts}))
        log.warning("outbox=%s topic=%s failed (%s): %s", msg.id, msg.topic, outcome, err)

    def sweep_sla(self) -> None:
        """Payer deadlines (navigator.sla). Any worker may run it; row locks keep two from colliding."""
        from datetime import UTC, datetime

        from navigator.sla import sweep
        try:
            found = sweep(self.factory, datetime.now(UTC))
            if any(found.values()):
                log.info("SLA sweep: %s", found)
        except Exception:
            log.exception("SLA sweep failed; will retry")

    def run_forever(self, sla: bool = False) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        log.info("worker %s started", self.worker_id)
        last_sweep = 0.0
        while not self._stop:
            if sla and time.monotonic() - last_sweep >= self.settings.sla_sweep_interval_seconds:
                self.sweep_sla()
                last_sweep = time.monotonic()
            # One message per claim: graph runs can be long, and a batch would age the later leases.
            if self.run_once(batch=1) == 0:
                time.sleep(self.settings.worker_poll_interval_seconds)
        log.info("worker %s stopped", self.worker_id)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    setup_tracing(settings, "navigator-worker")
    ehr = FhirClient(settings.ehr_base_url, settings.http_timeout_seconds)
    factory = session_factory()
    Worker(factory, build_handlers(settings, ehr, factory), settings, exclude=COMMIT_TOPICS).run_forever(sla=True)


if __name__ == "__main__":
    main()
