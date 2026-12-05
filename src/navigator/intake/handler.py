"""Intake: turn an EHR change notification into exactly one case.

Notifications are hints, not facts. We never trust the pushed payload: we re-read the order from the
EHR and decide from the current server state. Idempotency comes in three layers:

1. outbox.dedupe_key on (resource, versionId) suppresses repeated deliveries of the same version;
2. cases.order_ref is UNIQUE, so one order can never produce two cases;
3. the handler is a pure function of EHR state: re-running it changes nothing.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from navigator.audit.chain import AuditRecord, append
from navigator.db.models import Case, CaseEvent, CaseStatus
from navigator.db.outbox import enqueue
from navigator.errors import NotFoundError
from navigator.fhir.canonical import content_hash
from navigator.fhir.client import FhirClient

HCPCS_SYSTEMS = (
    "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets",
    "https://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets",
)
ACTOR = "service:intake"
TOPIC_ORDER_CHANGED = "ehr.order.changed"
TOPIC_CASE_CREATED = "case.created"


@dataclass(frozen=True)
class IntakeOutcome:
    action: str  # created | revised | duplicate | ignored | order_missing
    case_id: uuid.UUID | None = None
    reason: str | None = None


def service_code(order: dict[str, Any]) -> str | None:
    code = order.get("codeCodeableConcept") or order.get("code") or {}
    for c in code.get("coding", []):
        if c.get("system") in HCPCS_SYSTEMS and c.get("code"):
            return str(c["code"])
    return None


def eligibility_reason(order: dict[str, Any], watched: set[str]) -> str | None:
    """Return why an order is NOT ours to automate, or None if it is."""
    if order.get("resourceType") != "DeviceRequest":
        return f"unsupported resource type {order.get('resourceType')}"
    if order.get("status") != "active":
        return f"status={order.get('status')}"
    if order.get("intent") not in ("order", "original-order"):
        return f"intent={order.get('intent')}"
    code = service_code(order)
    if code is None:
        return "no HCPCS code"
    if code not in watched:
        return f"HCPCS {code} not in watched list"
    if not str(order.get("subject", {}).get("reference", "")).startswith("Patient/"):
        return "subject is not a Patient reference"
    return None


def handle_order_changed(session: Session, ehr: FhirClient, payload: dict[str, Any],
                         watched: set[str]) -> IntakeOutcome:
    rtype, rid = payload["resourceType"], payload["id"]
    order_ref = f"{rtype}/{rid}"
    existing = session.execute(select(Case).where(Case.order_ref == order_ref).with_for_update()).scalar()

    try:
        order = ehr.read(rtype, rid)
    except NotFoundError:
        if existing:
            session.add(CaseEvent(case_id=existing.id, from_status=existing.status, to_status=existing.status,
                                  event="order_missing", actor=ACTOR, reason="order no longer readable in EHR"))
            append(session, AuditRecord(actor=ACTOR, action="intake.order_missing", case_id=existing.id,
                                        resource=order_ref))
        return IntakeOutcome("order_missing", existing.id if existing else None)

    version = str(order.get("meta", {}).get("versionId", "1"))
    reason = eligibility_reason(order, watched)

    if existing is None:
        if reason:
            append(session, AuditRecord(actor=ACTOR, action="intake.ignored",
                                        resource=f"{order_ref}/_history/{version}",
                                        decision="ignored", details={"reason": reason}))
            return IntakeOutcome("ignored", reason=reason)
        case_id = uuid.uuid4()
        insurance = order.get("insurance") or [{}]
        stmt = insert(Case).values(
            id=case_id, order_ref=order_ref, order_version=version,
            patient_ref=order["subject"]["reference"], coverage_ref=insurance[0].get("reference"),
            service_code=service_code(order), status=CaseStatus.RECEIVED,
            priority="expedited" if order.get("priority") in ("urgent", "asap", "stat") else "standard",
        ).on_conflict_do_nothing(index_elements=["order_ref"]).returning(Case.id)
        if session.execute(stmt).scalar() is None:
            # Lost a race with a concurrent worker that created it first: that's the duplicate path.
            return IntakeOutcome("duplicate")
        session.add(CaseEvent(case_id=case_id, from_status=None, to_status=CaseStatus.RECEIVED, event="created",
                              actor=ACTOR))
        append(session, AuditRecord(actor=ACTOR, action="case.created", case_id=case_id,
                                    resource=f"{order_ref}/_history/{version}", decision="created",
                                    input_hash=content_hash(order)))
        enqueue(session, TOPIC_CASE_CREATED, {"case_id": str(case_id)}, dedupe_key=f"case.created:{case_id}")
        return IntakeOutcome("created", case_id)

    if version == existing.order_version:
        return IntakeOutcome("duplicate", existing.id)

    # A revision of an order we already track. Record it; the workflow decides what it means
    # (Phase 2: re-evaluate requirements, or escalate if the case is past approval).
    old = existing.order_version
    existing.order_version = version
    session.add(CaseEvent(case_id=existing.id, from_status=existing.status, to_status=existing.status,
                          event="order_revised", actor=ACTOR,
                          reason=f"version {old} -> {version}" + (f"; now ineligible: {reason}" if reason else "")))
    append(session, AuditRecord(actor=ACTOR, action="intake.order_revised", case_id=existing.id,
                                resource=f"{order_ref}/_history/{version}", input_hash=content_hash(order),
                                details={"previous_version": old, "ineligible_reason": reason}))
    return IntakeOutcome("revised", existing.id, reason)
