"""ORM models for the tables used by the running code.

The migration (`migrations/versions/0001_initial.py`) creates every table in the design (§4 of the
implementation plan). Tables are mapped here as the phases that use them land.
"""
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class CaseStatus:
    """Allowed case statuses (§3.1). Stored as text and enforced by a CHECK constraint."""

    RECEIVED = "RECEIVED"
    ELIGIBILITY_CHECKED = "ELIGIBILITY_CHECKED"
    REQUIREMENTS_KNOWN = "REQUIREMENTS_KNOWN"
    CLOSED_NO_PA = "CLOSED_NO_PA"
    DOCS_IN_PROGRESS = "DOCS_IN_PROGRESS"
    DRAFT_READY = "DRAFT_READY"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    PENDED = "PENDED"
    APPROVED = "APPROVED"
    DENIED = "DENIED"
    APPEAL_DRAFTED = "APPEAL_DRAFTED"
    CLOSED_APPROVED = "CLOSED_APPROVED"
    CANCELLED_BY_HUMAN = "CANCELLED_BY_HUMAN"
    ESCALATED = "ESCALATED"

    ALL = (
        RECEIVED, ELIGIBILITY_CHECKED, REQUIREMENTS_KNOWN, CLOSED_NO_PA, DOCS_IN_PROGRESS, DRAFT_READY,
        AWAITING_APPROVAL, SUBMITTING, SUBMITTED, PENDED, APPROVED, DENIED, APPEAL_DRAFTED,
        CLOSED_APPROVED, CANCELLED_BY_HUMAN, ESCALATED,
    )


class Case(Base):
    __tablename__ = "cases"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_ref: Mapped[str] = mapped_column(Text, unique=True)
    order_version: Mapped[str] = mapped_column(Text)
    patient_ref: Mapped[str | None] = mapped_column(Text)
    coverage_ref: Mapped[str | None] = mapped_column(Text)
    payer_id: Mapped[str | None] = mapped_column(Text)
    service_code: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default=CaseStatus.RECEIVED)
    sub_status: Mapped[str | None] = mapped_column(Text)
    graph_version: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(Text, default="standard")
    decision_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sla_state: Mapped[str | None] = mapped_column(Text)  # at_risk | breached
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CaseEvent(Base):
    __tablename__ = "case_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    from_status: Mapped[str | None] = mapped_column(Text)
    to_status: Mapped[str | None] = mapped_column(Text)
    event: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OutboxMessage(Base):
    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    topic: Mapped[str] = mapped_column(Text)
    dedupe_key: Mapped[str | None] = mapped_column(Text, unique=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_by: Mapped[str | None] = mapped_column(Text)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DeadLetter(Base):
    __tablename__ = "dead_letters"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    outbox_id: Mapped[int] = mapped_column(BigInteger)
    topic: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    error: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditEntry(Base):
    __tablename__ = "audit_log"

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    case_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    resource: Mapped[str | None] = mapped_column(Text)
    decision: Mapped[str | None] = mapped_column(Text)
    policy_ids: Mapped[list[str]] = mapped_column(ARRAY(String), default=list)
    input_hash: Mapped[str | None] = mapped_column(Text)
    output_hash: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    content_hash: Mapped[str] = mapped_column(Text)
    chain_pos: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    prev_hash: Mapped[str | None] = mapped_column(Text)
    row_hash: Mapped[str | None] = mapped_column(Text, unique=True)
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CrdResult(Base):
    __tablename__ = "crd_results"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    request_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    response_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    parsed: Mapped[dict[str, Any]] = mapped_column(JSONB)
    hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DtrPackage(Base):
    __tablename__ = "dtr_packages"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    questionnaire_url: Mapped[str] = mapped_column(Text)
    bundle_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Evidence(Base):
    __tablename__ = "evidence"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    kind: Mapped[str] = mapped_column(Text)  # fhir_element | text_span | cql_result
    source_ref: Mapped[str] = mapped_column(Text)
    source_hash: Mapped[str] = mapped_column(Text)
    element_path: Mapped[str | None] = mapped_column(Text)
    quote: Mapped[str | None] = mapped_column(Text)
    start_offset: Mapped[int | None] = mapped_column(Integer)
    end_offset: Mapped[int | None] = mapped_column(Integer)
    value: Mapped[Any] = mapped_column(JSONB)
    verified: Mapped[bool] = mapped_column(default=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Answer(Base):
    __tablename__ = "answers"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    link_id: Mapped[str] = mapped_column(Text)
    answer: Mapped[Any] = mapped_column(JSONB)  # list of FHIR QuestionnaireResponse answer objects
    evidence_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)), default=list)
    method: Mapped[str] = mapped_column(Text)  # cql | llm | human
    confidence: Mapped[float | None]
    status: Mapped[str] = mapped_column(Text)  # proposed | verified | blocked | edited | unanswered
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Critique(Base):
    __tablename__ = "critiques"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    round: Mapped[int] = mapped_column(Integer)
    criterion: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)  # met | not_met | unclear
    chunk_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)), default=list)
    gap: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, default="llm")  # rules | llm
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PasBundle(Base):
    __tablename__ = "pas_bundles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    version: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(Text, unique=True)
    bundle_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    bundle_hash: Mapped[str] = mapped_column(Text)
    validation_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    bundle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pas_bundles.id"))
    bundle_hash: Mapped[str] = mapped_column(Text)
    approver_sub: Mapped[str] = mapped_column(Text)
    approver_role: Mapped[str] = mapped_column(Text)  # clinician | pa_coordinator
    attestation_text: Mapped[str] = mapped_column(Text)
    decision: Mapped[str] = mapped_column(Text)  # approve | request_changes | cancel
    comments: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Submission(Base):
    __tablename__ = "submissions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    bundle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pas_bundles.id"))
    idempotency_key: Mapped[str] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(Integer)
    payer_claim_id: Mapped[str | None] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(Integer)
    response_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    review_action: Mapped[str | None] = mapped_column(Text)
    auth_number: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Inquiry(Base):
    __tablename__ = "inquiries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    submission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("submissions.id"))
    http_status: Mapped[int | None] = mapped_column(Integer)
    claim_response_id: Mapped[str | None] = mapped_column(Text)
    review_action: Mapped[str | None] = mapped_column(Text)
    auth_number: Mapped[str | None] = mapped_column(Text)
    matched: Mapped[bool] = mapped_column()
    response_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CodeCache(Base):
    __tablename__ = "code_cache"

    system: Mapped[str] = mapped_column(Text, primary_key=True)
    code: Mapped[str] = mapped_column(Text, primary_key=True)
    valid: Mapped[bool] = mapped_column()
    display: Mapped[str | None] = mapped_column(Text)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PolicyChunk(Base):
    __tablename__ = "policy_chunks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(Text)        # e.g. CMS Coverage API
    doc_id: Mapped[str] = mapped_column(Text)        # e.g. NCD 240.2
    version: Mapped[str] = mapped_column(Text)
    section: Mapped[str] = mapped_column(Text)
    ord: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text)
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # embedding (vector) and tsv (generated) are read and written with SQL only


class LlmCall(Base):
    __tablename__ = "llm_calls"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cases.id"))
    role: Mapped[str] = mapped_column(Text)
    model_alias: Mapped[str] = mapped_column(Text)
    model_id: Mapped[str] = mapped_column(Text)
    prompt_version: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(Text)
    output_hash: Mapped[str | None] = mapped_column(Text)
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float | None]
    cache_hit: Mapped[bool] = mapped_column(default=False)
    error: Mapped[str | None] = mapped_column(Text)
    request_json: Mapped[Any] = mapped_column(JSONB)
    response_text: Mapped[str | None] = mapped_column(Text)
    parsed_json: Mapped[Any] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text, default="ok")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Extraction(Base):
    __tablename__ = "extractions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    source_ref: Mapped[str] = mapped_column(Text)
    source_hash: Mapped[str] = mapped_column(Text)
    llm_call_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("llm_calls.id"))
    accepted: Mapped[int] = mapped_column(Integer)
    rejected: Mapped[int] = mapped_column(Integer)
    rejections: Mapped[Any] = mapped_column(JSONB, default=list)
    injection_score: Mapped[float] = mapped_column(default=0.0)
    injection_signals: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SettingsFlag(Base):
    """System-wide switches, e.g. `autonomy_mode` (normal | assist_only | off). Changes are audited."""

    __tablename__ = "settings_flags"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AnswerAck(Base):
    """A reviewer's acknowledgement of one flagged item (`item:<linkId>` or `criterion:<id>`) on one
    bundle. Approval is refused until every required item is acknowledged (plan §6.6)."""

    __tablename__ = "answer_acks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    bundle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pas_bundles.id"))
    item: Mapped[str] = mapped_column(Text)
    user_sub: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AppealDraftRow(Base):
    """A drafted reconsideration letter (docs/appeal.py). Never sent by the system."""

    __tablename__ = "appeal_drafts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cases.id"))
    llm_call_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("llm_calls.id"))
    draft_json: Mapped[Any] = mapped_column(JSONB)
    items_json: Mapped[Any] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text, default="draft")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
