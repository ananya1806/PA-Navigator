"""Graph nodes: one per step of §3.2. Every node is idempotent.

A node first looks at the case status in Postgres (the source of truth). If its work is already
done it does nothing, so a node that re-runs after a crash (work committed, checkpoint not yet
written) is harmless. External reads (CRD, DTR, EHR) may repeat; external *writes* never happen
here. The payer submit belongs to the Commit Service.

Errors: TransientError propagates (the outbox retries and the graph resumes from its last
checkpoint). PermanentError / InvariantViolation escalate the case to a human (fail closed).
"""
from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypedDict

from langgraph.types import interrupt
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from navigator.audit.chain import AuditRecord, append
from navigator.config import Settings
from navigator.cql_client import CqlClient
from navigator.db.models import (
    Answer,
    AppealDraftRow,
    Case,
    CaseEvent,
    CrdResult,
    Critique,
    DtrPackage,
    Evidence,
    Extraction,
    Inquiry,
    PasBundle,
    PolicyChunk,
    Submission,
)
from navigator.db.models import CaseStatus as S
from navigator.db.outbox import enqueue
from navigator.docs import appeal, critic, extract, mapper
from navigator.docs.criteria import CRITERIA, evaluate, value_of
from navigator.docs.extract import note_text
from navigator.docs.grounding import verify_evidence
from navigator.docs.injection import scan
from navigator.docs.mapper import FactRef
from navigator.docs.prepopulate import ProposedAnswer, patient_data_hash, prepopulate
from navigator.docs.questionnaire import answerable
from navigator.errors import InvariantViolation, PermanentError, Unavailable
from navigator.fhir.canonical import content_hash
from navigator.fhir.client import FhirClient
from navigator.gateway.policy import PermissionDenied
from navigator.gateway.tools import Scope, ToolGateway
from navigator.governance import autonomy_mode
from navigator.llm.gateway import LlmGateway
from navigator.pas.bundle import answer_origin, build_pas_bundle, build_questionnaire_response, idempotency_key
from navigator.pas.validate import validate_bundle
from navigator.payer.crd import CrdClient, build_order_sign_request, parse_crd_response
from navigator.payer.dtr import DtrClient, build_package_request, parse_package
from navigator.phi.pseudonymise import Pseudonymiser
from navigator.policy.search import PolicyHit, policy_search
from navigator.telemetry import span
from navigator.workflow.transitions import TERMINAL, approval_for, latest_bundle, transition

log = logging.getLogger(__name__)
ACTOR = "service:workflow"
TOPIC_COMMIT_SUBMIT = "commit.submit"
TOPIC_PAS_INQUIRE = "pas.inquire"
TOPIC_CASE_RESUME = "case.resume"
MAX_NOTES = 10  # most recent notes read per case


class CaseState(TypedDict, total=False):
    case_id: str
    last_node: str


@dataclass
class Deps:
    factory: sessionmaker[Session]
    settings: Settings
    ehr: FhirClient
    crd: CrdClient
    dtr: DtrClient
    cql: CqlClient
    gateway: ToolGateway
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    # None = $validate on the EHR (see pas/validate.py); tests inject a stand-in.
    structural_validator: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    llm: LlmGateway | None = None


# ---------------------------------------------------------------------------------------------- helpers

def _cid(state: CaseState) -> uuid.UUID:
    return uuid.UUID(state["case_id"])


def _load(s: Session, case_id: uuid.UUID, lock: bool = True) -> Case:
    q = select(Case).where(Case.id == case_id)
    case = s.execute(q.with_for_update() if lock else q).scalar()
    if case is None:
        raise InvariantViolation(f"case {case_id} does not exist")
    return case


def status_of(factory: sessionmaker[Session], case_id: uuid.UUID) -> str:
    with factory() as s:
        return _load(s, case_id, lock=False).status


def escalate(factory: sessionmaker[Session], case_id: uuid.UUID, reason: str, actor: str = ACTOR) -> None:
    with factory() as s, s.begin():
        case = _load(s, case_id)
        if case.status in TERMINAL or case.status == S.ESCALATED:
            return
        transition(s, case_id, case.status, S.ESCALATED, actor, reason[:1000], event="escalated")


def _chaos(point: str) -> None:
    """Fault injection for the worker-kill test (§8.5): NAV_CHAOS_KILL_AT=<node> hard-kills the
    process the first time that node starts (a marker file makes it fire once)."""
    if os.environ.get("NAV_CHAOS_KILL_AT") != point:
        return
    marker = os.environ.get("NAV_CHAOS_MARKER", "/tmp/nav-chaos-fired")  # noqa: S108 - test-only path
    if os.path.exists(marker):
        return
    open(marker, "w").close()  # noqa: SIM115
    log.error("CHAOS: killing worker at node %s", point)
    os._exit(137)


def guarded(name: str, deps: Deps, fn: Callable[[Deps, uuid.UUID], None]) -> Callable[[CaseState], CaseState]:
    """Wrap a node body: chaos hook, then escalate on permanent failure. Transient errors propagate."""
    def node(state: CaseState) -> CaseState:
        _chaos(name)
        case_id = _cid(state)
        try:
            with span(f"node.{name}", **{"case.id": str(case_id), "node": name}):
                fn(deps, case_id)
        except Unavailable as e:
            _park(deps.factory, case_id, e, name)
            raise
        except (PermanentError, InvariantViolation) as e:
            log.warning("case %s: %s failed permanently: %s", case_id, name, e)
            escalate(deps.factory, case_id, f"{name}: {type(e).__name__}: {e}")
        return {"last_node": name}
    return node


def _park(factory: sessionmaker[Session], case_id: uuid.UUID, e: Unavailable, node: str) -> None:
    """Show why a case is waiting (`sub_status`), and say so once per outage on its timeline."""
    with factory() as s, s.begin():
        case = _load(s, case_id)
        if case.sub_status == e.sub_status:
            return
        case.sub_status = e.sub_status
        s.add(CaseEvent(case_id=case_id, from_status=case.status, to_status=case.status, event="parked",
                        actor=ACTOR, reason=f"{node}: {e.dependency} unavailable, resuming automatically ({e})"[:1000]))


def _scope(case: Case) -> Scope:
    if not case.patient_ref:
        raise InvariantViolation(f"case {case.id} has no patient")
    return Scope(case.id, case.patient_ref)


# ---------------------------------------------------------------------------------------- step 2: eligibility

def check_eligibility(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.RECEIVED:
            return
        coverage_ref = case.coverage_ref
    if not coverage_ref:
        raise PermanentError("order has no insurance (Coverage) reference")
    cov = d.ehr.read_ref(coverage_ref)
    today = d.clock().date()
    period = cov.get("period") or {}
    problems = []
    if cov.get("status") != "active":
        problems.append(f"coverage status is {cov.get('status')}")
    if period.get("start") and date.fromisoformat(period["start"][:10]) > today:
        problems.append("coverage has not started")
    if period.get("end") and date.fromisoformat(period["end"][:10]) < today:
        problems.append("coverage has ended")
    payer_ref = ((cov.get("payor") or [{}])[0]).get("reference")
    with d.factory() as s, s.begin():
        case = _load(s, case_id)
        if case.status != S.RECEIVED:
            return
        case.payer_id = payer_ref
        if problems:
            transition(s, case_id, S.RECEIVED, S.ESCALATED, ACTOR, "; ".join(problems), event="escalated")
        else:
            transition(s, case_id, S.RECEIVED, S.ELIGIBILITY_CHECKED, ACTOR,
                       "local Coverage check (Stedi 270/271 arrives with the eligibility integration)")


# ------------------------------------------------------------------------------- steps 3-4: CRD + card parse

def discover_requirements(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.ELIGIBILITY_CHECKED:
            return
        order_ref, cov_ref, payer_ref = case.order_ref, case.coverage_ref, case.payer_id
    order = d.ehr.read_ref(order_ref)
    patient = d.ehr.read_ref(order["subject"]["reference"])
    coverage = d.ehr.read_ref(str(cov_ref))
    payer_org = d.ehr.read_ref(payer_ref) if payer_ref else None
    request = build_order_sign_request(
        order=order, patient=patient, coverage=coverage, payer_org=payer_org,
        user_ref=order.get("requester", {}).get("reference", "PractitionerRole/unknown"),
        fhir_server=d.settings.ehr_base_url, hook_instance=str(uuid.uuid5(case_id, "crd:order-sign")))
    response = d.crd.order_sign(request)
    decision = parse_crd_response(response, cov_ref, d.settings.payer_crd_profile)
    with d.factory() as s, s.begin():
        case = _load(s, case_id)
        if case.status != S.ELIGIBILITY_CHECKED:
            return
        s.add(CrdResult(case_id=case_id, request_json=request, response_json=response,
                        parsed=decision.to_json(), hash=content_hash(response)))
        append(s, AuditRecord(actor="service:crd", action="crd.order_sign", case_id=case_id,
                              resource=order_ref, decision=decision.requirement,
                              input_hash=content_hash(request), output_hash=content_hash(response),
                              details={"why": decision.why, "questionnaires": decision.questionnaires}))
        transition(s, case_id, S.ELIGIBILITY_CHECKED, S.REQUIREMENTS_KNOWN, "service:crd", decision.why)
        if decision.requirement == "no_pa" and autonomy_mode(s) != "normal":
            # T1 auto-closes stop outside normal mode (plan §5.6): a person confirms "no PA needed".
            transition(s, case_id, S.REQUIREMENTS_KNOWN, S.ESCALATED, "service:crd",
                       f"{decision.why}; autonomy is {autonomy_mode(s)}, so a person confirms the no-PA close",
                       event="escalated")
        elif decision.requirement == "no_pa":
            transition(s, case_id, S.REQUIREMENTS_KNOWN, S.CLOSED_NO_PA, "service:crd", decision.why)
        elif decision.requirement == "pa_needed" and decision.questionnaires:
            transition(s, case_id, S.REQUIREMENTS_KNOWN, S.DOCS_IN_PROGRESS, "service:crd", decision.why)
        else:
            reason = decision.why if decision.requirement == "unknown" else "PA needed but no questionnaire named"
            transition(s, case_id, S.REQUIREMENTS_KNOWN, S.ESCALATED, "service:crd", reason, event="escalated")


def _crd_questionnaire(s: Session, case_id: uuid.UUID) -> str:
    row = s.execute(select(CrdResult).where(CrdResult.case_id == case_id)
                    .order_by(CrdResult.id.desc()).limit(1)).scalar()
    if row is None or not row.parsed.get("questionnaires"):
        raise InvariantViolation(f"case {case_id}: no CRD questionnaire on record")
    return str(row.parsed["questionnaires"][0])


# ------------------------------------------------------------------------------------- step 5: DTR package

def fetch_package(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.DOCS_IN_PROGRESS:
            return
        q_url = _crd_questionnaire(s, case_id)
        have = s.execute(select(DtrPackage.id).where(DtrPackage.case_id == case_id,
                                                     DtrPackage.questionnaire_url == q_url)).first()
        cov_ref = str(case.coverage_ref)
    if have:
        return
    package = d.dtr.questionnaire_package(build_package_request(d.ehr.read_ref(cov_ref), q_url))
    parse_package(package, q_url)  # fail now (escalate) if the questionnaire isn't in it
    with d.factory() as s, s.begin():
        s.add(DtrPackage(case_id=case_id, questionnaire_url=q_url, bundle_json=package, hash=content_hash(package)))
        append(s, AuditRecord(actor="service:dtr", action="dtr.package_fetched", case_id=case_id,
                              resource=q_url, output_hash=content_hash(package)))


def _package(s: Session, case_id: uuid.UUID) -> tuple[str, Any]:
    q_url = _crd_questionnaire(s, case_id)
    row = s.execute(select(DtrPackage).where(DtrPackage.case_id == case_id, DtrPackage.questionnaire_url == q_url)
                    .order_by(DtrPackage.id.desc()).limit(1)).scalar()
    if row is None:
        raise InvariantViolation(f"case {case_id}: DTR package missing")
    return q_url, parse_package(row.bundle_json, q_url)


def _patient_bundle(ehr: FhirClient, patient_ref: str, coverage_ref: str | None) -> dict[str, Any]:
    """The patient's data for CQL, fetched read-only and scoped to this one patient."""
    resources = [ehr.read_ref(patient_ref)]
    if coverage_ref:
        resources.append(ehr.read_ref(coverage_ref))
    for rtype in ("Condition", "Observation"):
        resources += ehr.search(rtype, {"patient": patient_ref, "_count": "200"}, max_pages=2)
    return {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": r} for r in resources]}


def _save_answers(s: Session, case_id: uuid.UUID, proposed: list[ProposedAnswer], status: str) -> None:
    for p in proposed:
        ev_ids = list(p.evidence_ids)
        for ev in p.evidence:
            s.add(Evidence(case_id=case_id, **ev))
            ev_ids.append(ev["id"])
        s.execute(delete(Answer).where(Answer.case_id == case_id, Answer.link_id == p.link_id))
        s.add(Answer(case_id=case_id, link_id=p.link_id, answer=p.answer, evidence_ids=ev_ids,
                     method=p.method, confidence=p.confidence, status=status))


# ------------------------------------------------------------------------- step 6: CQL pre-population

def prepopulate_answers(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.DOCS_IN_PROGRESS:
            return
        _, pkg = _package(s, case_id)
        patient_ref, cov_ref = str(case.patient_ref), case.coverage_ref
    bundle = _patient_bundle(d.ehr, patient_ref, cov_ref)
    result = prepopulate(pkg.questionnaire, pkg.libraries, pkg.library_ids, bundle, d.cql)
    with d.factory() as s, s.begin():
        if _load(s, case_id).status != S.DOCS_IN_PROGRESS:
            return
        s.execute(delete(Answer).where(Answer.case_id == case_id, Answer.method.in_(("cql", "llm"))))
        _save_answers(s, case_id, result.answers, "verified")
        append(s, AuditRecord(actor="service:cql", action="dtr.prepopulated", case_id=case_id,
                              decision=f"{len(result.answers)} answered",
                              details={"unanswered": result.unanswered}))


# ----------------------------------------------------- step 7: evidence gathering (Quarantined Extractor)

def _order_date(order: dict[str, Any], fallback: datetime) -> date:
    when = order.get("authoredOn")
    return date.fromisoformat(when[:10]) if when else fallback.date()


def gather_evidence(d: Deps, case_id: uuid.UUID) -> None:
    """Read the patient's notes through the tool-less extractor. Each document once per content hash."""
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.DOCS_IN_PROGRESS:
            return
        patient_ref, order_ref = str(case.patient_ref), case.order_ref
        done = {(r.source_ref, r.source_hash) for r in s.execute(
            select(Extraction).where(Extraction.case_id == case_id)).scalars()}
    llm = _llm(d)
    order, patient = d.ehr.read_ref(order_ref), d.ehr.read_ref(patient_ref)
    anchor = _order_date(order, d.clock())
    ps = Pseudonymiser(patient, anchor)
    docs = d.ehr.search("DocumentReference", {"patient": patient_ref, "_count": str(MAX_NOTES), "_sort": "-date"},
                        max_pages=1)
    secret = d.settings.llm_marker_secret.get_secret_value()
    for doc in docs[:MAX_NOTES]:
        if doc.get("status") not in (None, "current") or (doc.get("subject") or {}).get("reference") != patient_ref:
            continue
        text = note_text(doc)
        ref = f"DocumentReference/{doc['id']}"
        if text is None or (ref, content_hash({"text": text})) in done:
            continue
        pseudo, flagged = ps.apply(text), scan(text)
        when = doc.get("date")
        note_when = f"[DATE{(date.fromisoformat(when[:10]) - anchor).days:+d}d]" if when else None
        result = llm.complete(role=extract.ROLE, prompt_version=extract.PROMPT_VERSION, system=extract.SYSTEM,
                              user=extract.user_message(pseudo.text, note_when, secret),
                              schema=extract.ExtractedFacts, case_id=case_id, phi_identifiers=ps.identifiers(),
                              check=extract.check_against(pseudo.text), soft_check=True)
        accepted, rejected = extract.accept_facts(pseudo, result.value.facts, flagged)
        with d.factory() as s, s.begin():
            if _load(s, case_id).status != S.DOCS_IN_PROGRESS:
                return
            for fact in accepted:
                s.add(Evidence(case_id=case_id, **extract.evidence_row(fact, ref, text)))
            rejections = [{"fact_type": r.fact.fact_type, "reason": r.reason} for r in rejected]
            s.add(Extraction(case_id=case_id, source_ref=ref, source_hash=content_hash({"text": text}),
                             llm_call_id=result.call_id, accepted=len(accepted), rejected=len(rejected),
                             rejections=rejections, injection_score=flagged.score,
                             injection_signals=sorted({x for sp in flagged.spans for x in sp.signals})))
            append(s, AuditRecord(actor="agent:" + extract.ROLE, action="evidence.extracted", case_id=case_id,
                                  resource=ref, decision=f"{len(accepted)} accepted, {len(rejected)} rejected",
                                  output_hash=content_hash(result.value.model_dump(mode="json")),
                                  details={"model": result.model, "cache_hit": result.cache_hit,
                                           "rejections": rejections}))
            if flagged.spans:
                append(s, AuditRecord(actor="service:injection-scan", action="security.injection_suspected",
                                      case_id=case_id, resource=ref, decision=f"score {flagged.score}",
                                      details={"signals": sorted({x for sp in flagged.spans for x in sp.signals}),
                                               "facts_rejected_in_span": sum(
                                                   1 for r in rejected if "injected" in r.reason)}))


def _llm(d: Deps) -> LlmGateway:
    if d.llm is None:
        raise InvariantViolation("no LLM gateway configured")
    return d.llm


def _facts(s: Session, case_id: uuid.UUID) -> list[FactRef]:
    # Short ids must be stable across rounds and replays: document order, not row-id order.
    rows = s.execute(select(Evidence).where(Evidence.case_id == case_id, Evidence.kind == "text_span")
                     .order_by(Evidence.created_at, Evidence.source_ref, Evidence.start_offset,
                               Evidence.end_offset, Evidence.id)).scalars().all()
    return [FactRef(f"F{i + 1}", r.id, dict(r.value)) for i, r in enumerate(rows)]


# ------------------------------------------------------------------------------ step 8: answer mapping

MAPPABLE = {"decimal", "integer", "boolean", "choice", "open-choice", "date"}


def map_answers(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.DOCS_IN_PROGRESS:
            return
        _, pkg = _package(s, case_id)
        answered = set(s.execute(select(Answer.link_id).where(Answer.case_id == case_id)).scalars())
        facts = _facts(s, case_id)
        rnd = _llm_round(s, case_id)
        hints = [c.gap for c in s.execute(select(Critique).where(
            Critique.case_id == case_id, Critique.round == rnd - 1, Critique.source == "llm",
            Critique.status != "met")).scalars() if c.gap]
        order_ref, patient_ref = case.order_ref, str(case.patient_ref)
    items = {i["linkId"]: i for i in answerable(pkg.questionnaire)
             if i["linkId"] not in answered and i.get("type") in MAPPABLE}
    if not items or not facts:
        return
    by_id = {f.short_id: f for f in facts}
    order = d.ehr.read_ref(order_ref)
    ps = Pseudonymiser(d.ehr.read_ref(patient_ref), _order_date(order, d.clock()))
    try:
        result = _llm(d).complete(
            role=mapper.ROLE, prompt_version=mapper.PROMPT_VERSION, system=mapper.SYSTEM,
            user=mapper.user_message(list(items.values()), facts, hints), schema=mapper.ProposedAnswers,
            case_id=case_id, phi_identifiers=ps.identifiers(), check=mapper.check_against(items, by_id))
    except PermissionDenied:
        raise  # kill switch / budget: the case goes to a person, it doesn't carry on without answers
    except PermanentError as e:
        # The mapper is fenced: if it can't produce valid answers, the items stay unanswered and the
        # criteria check decides what that means. Nothing is guessed.
        with d.factory() as s, s.begin():
            append(s, AuditRecord(actor="agent:" + mapper.ROLE, action="answers.mapping_failed", case_id=case_id,
                                  decision="no answers", details={"error": str(e)[:500]}))
        return
    anchor = _order_date(order, d.clock())
    proposed = [ProposedAnswer(a.link_id, mapper.to_fhir_answer(a, items[a.link_id], anchor), "llm", [],
                               a.confidence, [by_id[f].evidence_id for f in a.facts])
                for a in result.value.answers]
    with d.factory() as s, s.begin():
        if _load(s, case_id).status != S.DOCS_IN_PROGRESS:
            return
        _save_answers(s, case_id, proposed, "proposed")
        append(s, AuditRecord(actor="agent:" + mapper.ROLE, action="answers.mapped", case_id=case_id,
                              decision=f"{len(proposed)} proposed", output_hash=content_hash(
                                  result.value.model_dump(mode="json")),
                              details={"model": result.model, "cache_hit": result.cache_hit, "hints": hints}))


# ------------------------------------------------------------------------- step 9: grounding verification

O2_CODES = {"2703-7": "pao2_mmhg", "2708-6": "spo2_percent", "59408-5": "spo2_percent"}
TOLERANCE = {"spo2_percent": 1.0, "pao2_mmhg": 2.0}
CONTEXT_SYSTEM = "http://pa-navigator.example/CodeSystem/measurement-context"


def _structured_o2(ehr: FhirClient, patient_ref: str) -> list[dict[str, Any]]:
    out = []
    codes = ",".join(f"http://loinc.org|{c}" for c in O2_CODES)
    for o in ehr.search("Observation", {"patient": patient_ref, "code": codes, "_count": "100"}, max_pages=1):
        code = next((c["code"] for c in o.get("code", {}).get("coding", []) if c.get("code") in O2_CODES), None)
        value = (o.get("valueQuantity") or {}).get("value")
        if code is None or value is None or o.get("status") not in ("final", "amended", "corrected"):
            continue
        ctx = next((cc.get("code") for comp in o.get("component", [])
                    for cc in (comp.get("valueCodeableConcept") or {}).get("coding", [])
                    if cc.get("system") == CONTEXT_SYSTEM), None)
        out.append({"ref": f"Observation/{o['id']}", "kind": O2_CODES[code], "context": ctx, "value": float(value),
                    "date": str(o.get("effectiveDateTime", ""))[:10]})
    return sorted(out, key=lambda x: x["date"])


def find_conflicts(facts: list[Evidence], observations: list[dict[str, Any]]) -> list[str]:
    """Two sources that disagree about a test of the same kind and context (beyond TOLERANCE):
    a note vs the latest structured result, or (Phase 5, from the adversarial suite) two different
    notes when nothing structured settles it. Repeat readings within one note are not a conflict.
    (ABG vs oximetry is not a conflict either: the policy prefers the ABG.)

    A note value whose context the quote doesn't state ("PaO2 50 mmHg", with "at rest" left out of the
    quote, so the extractor's qualifier was downgraded) is still checked against the chart: it conflicts
    when it matches none of the charted results of that kind (the latest in each context) and the chart
    has a resting or context-less result to compare with. Not knowing the context must not hide a
    contradiction (Phase 6, golden case 35 in the live pass^3 run). A value matching any charted context
    is that test read without its qualifier; and with only sleep or exercise results charted, a different
    value is expected (those pathways are about values that differ from rest)."""
    out = []
    usable = []
    for ev in facts:
        v = ev.value or {}
        kind, number, ctx = v.get("fact_type"), v.get("number"), v.get("context")
        if kind not in TOLERANCE or number is None or v.get("oxygen") == "supplemental":
            continue
        if ctx in (None, "unknown"):
            latest_by_ctx = {o["context"]: o for o in observations if o["kind"] == kind}  # sorted: latest wins
            charted = list(latest_by_ctx.values())
            baseline = any(c in (None, "rest") for c in latest_by_ctx)
            if baseline and all(abs(o["value"] - float(number)) > TOLERANCE[kind] for o in charted):
                seen = ", ".join(f"{o['value']:g} ({o['context'] or 'context not recorded'}, {o['ref']}, {o['date']})"
                                 for o in charted)
                out.append(f"{ev.source_ref} says \"{ev.quote}\" ({kind} {float(number):g}, context not stated) "
                           f"but the chart records {seen}")
            continue
        usable.append((ev, kind, float(number), ctx))
        same = [o for o in observations if o["kind"] == kind and o["context"] == ctx]
        if not same:
            continue
        latest = same[-1]
        if abs(latest["value"] - float(number)) > TOLERANCE[kind]:
            out.append(f"{ev.source_ref} says \"{ev.quote}\" ({kind} {float(number):g} at {ctx}) but "
                       f"{latest['ref']} ({latest['date']}) records {latest['value']:g}")
    for i, (a, kind, x, ctx) in enumerate(usable):
        if any(o["kind"] == kind and o["context"] == ctx for o in observations):
            continue  # the structured result is the reference; compared above
        for b, kind2, y, ctx2 in usable[i + 1:]:
            if b.source_ref != a.source_ref and (kind2, ctx2) == (kind, ctx) and abs(x - y) > TOLERANCE[kind]:
                out.append(f"{a.source_ref} says \"{a.quote}\" ({kind} {x:g} at {ctx}) but {b.source_ref} says "
                           f"\"{b.quote}\" ({y:g})")
    return out


def verify_grounding(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.DOCS_IN_PROGRESS:
            return
        patient_ref = str(case.patient_ref)
        pending = s.execute(select(Answer).where(Answer.case_id == case_id,
                                                 Answer.status == "proposed")).scalars().all()
        work = [(a.id, [{"kind": e.kind, "source_ref": e.source_ref, "source_hash": e.source_hash,
                         "element_path": e.element_path, "value": e.value, "verified": e.verified, "id": e.id,
                         "quote": e.quote, "start_offset": e.start_offset, "end_offset": e.end_offset}
                        for e in s.execute(select(Evidence).where(Evidence.id.in_(a.evidence_ids))).scalars()])
                for a in pending]
        note_facts = s.execute(select(Evidence).where(Evidence.case_id == case_id,
                                                      Evidence.kind == "text_span")).scalars().all()
        rnd = _llm_round(s, case_id)
    verdicts = []
    for answer_id, evs in work:
        checks = [(ev["id"], *verify_evidence(ev, d.ehr)) for ev in evs]
        ok = bool(checks) and all(c[1] for c in checks)
        verdicts.append((answer_id, ok, checks))
    conflicts = find_conflicts(list(note_facts), _structured_o2(d.ehr, patient_ref)) if note_facts else []
    with d.factory() as s, s.begin():
        if _load(s, case_id).status != S.DOCS_IN_PROGRESS:
            return
        for answer_id, ok, checks in verdicts:
            a = s.get(Answer, answer_id)
            if a is None:
                continue
            a.status = "verified" if ok else "blocked"
            for ev_id, good, _why in checks:
                ev = s.get(Evidence, ev_id)
                if ev is not None and good:
                    ev.verified, ev.verified_at = True, func.now()
            append(s, AuditRecord(actor="service:grounding", action="answer.grounding", case_id=case_id,
                                  resource=a.link_id, decision=a.status,
                                  details={"checks": [{"evidence": str(c[0]), "ok": c[1], "why": c[2]}
                                                      for c in checks]}))
        s.execute(delete(Critique).where(Critique.case_id == case_id, Critique.round == rnd,
                                         Critique.criterion == "CONFLICT"))
        for c in conflicts:
            s.add(Critique(case_id=case_id, round=rnd, criterion="CONFLICT", status="not_met", gap=c[:1000],
                           source="rules"))
        if conflicts:
            append(s, AuditRecord(actor="service:grounding", action="evidence.conflict", case_id=case_id,
                                  decision=f"{len(conflicts)} conflict(s)", details={"conflicts": conflicts}))


# ------------------------------------------------------------------- step 10: criteria + policy critique

def _llm_round(s: Session, case_id: uuid.UUID) -> int:
    """The critique round in progress: one more than the last round the LLM critic completed."""
    done = s.execute(select(func.max(Critique.round)).where(Critique.case_id == case_id,
                                                            Critique.source == "llm")).scalar()
    return (done or 0) + 1


def critique(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.DOCS_IN_PROGRESS:
            return
        _, pkg = _package(s, case_id)
        answers = s.execute(select(Answer).where(Answer.case_id == case_id)).scalars().all()
        rnd = _llm_round(s, case_id)
        conflicts = [c.gap for c in s.execute(select(Critique).where(
            Critique.case_id == case_id, Critique.round == rnd, Critique.criterion == "CONFLICT")).scalars()]
        cited = {e for a in answers for e in a.evidence_ids}
        unused_facts = [f for f in _facts(s, case_id) if f.evidence_id not in cited]
        order_ref, patient_ref = case.order_ref, str(case.patient_ref)
    blocked = [a.link_id for a in answers if a.status == "blocked"]
    verified = {a.link_id: a.answer for a in answers if a.status == "verified"}
    items = {i["linkId"]: i for i in answerable(pkg.questionnaire)}
    order = d.ehr.read_ref(order_ref)
    order_date = _order_date(order, d.clock())
    evaluation = evaluate(verified, order_date, d.settings.test_recency_review_days)

    # The LLM critic: explanation and citations for the reviewer. Advisory; it never sets the route.
    assessed = sorted({r.criterion for r in evaluation.results if r.criterion in critic.QUERIES} | {"TESTER"})
    hits: dict[str, PolicyHit] = {}
    with d.factory() as s:
        for crit in assessed:
            for h in policy_search(s, critic.QUERIES[crit], k=2):
                if h.id not in {x.id for x in hits.values()}:
                    hits[f"P{len(hits) + 1}"] = h
    draft = [{"link_id": k, "item": items[k].get("text"), "answer": value_of(v)} for k, v in sorted(verified.items())
             if k in items]
    assessment = None
    if hits:
        ps = Pseudonymiser(d.ehr.read_ref(patient_ref), order_date)
        try:
            assessment = _llm(d).complete(
                role=critic.ROLE, prompt_version=critic.PROMPT_VERSION, system=critic.SYSTEM,
                user=critic.user_message(draft, hits, assessed), schema=critic.CriteriaAssessment,
                case_id=case_id, phi_identifiers=ps.identifiers(), check=critic.check_against(set(hits)))
        except PermissionDenied:
            raise
        except PermanentError as e:
            log.warning("case %s: policy critic unavailable: %s", case_id, e)

    with d.factory() as s, s.begin():
        if _load(s, case_id).status != S.DOCS_IN_PROGRESS:
            return
        if blocked:
            transition(s, case_id, S.DOCS_IN_PROGRESS, S.ESCALATED, "service:grounding",
                       f"evidence failed verification for {', '.join(blocked)}", event="escalated")
            return
        for r in evaluation.results:
            s.add(Critique(case_id=case_id, round=rnd, criterion=r.criterion, status=_crit_status(r.status),
                           gap=r.why if not r.missing else f"{r.why} (missing: {', '.join(r.missing)})",
                           source="rules"))
        llm_gaps = []
        if assessment is not None:
            for a in assessment.value.assessments:
                s.add(Critique(case_id=case_id, round=rnd, criterion=a.criterion, status=a.status,
                               chunk_ids=[hits[c].id for c in a.chunks], gap=a.gap, source="llm"))
                if a.status != "met" and a.gap:
                    llm_gaps.append(a.gap)
        else:  # record the round even without the critic, so loops stay bounded
            s.add(Critique(case_id=case_id, round=rnd, criterion="CRITIC", status="unclear",
                           gap="policy critic unavailable; deterministic criteria only", source="llm"))
        append(s, AuditRecord(actor="service:criteria", action="criteria.evaluated", case_id=case_id,
                              decision=evaluation.verdict, details={
                                  "round": rnd, "missing": evaluation.missing, "flags": evaluation.flags,
                                  "critic": assessment.value.model_dump(mode="json") if assessment else None}))

        if conflicts:
            transition(s, case_id, S.DOCS_IN_PROGRESS, S.ESCALATED, ACTOR,
                       "conflicting evidence: " + " | ".join(c for c in conflicts if c)[:900], event="escalated")
        elif evaluation.verdict == "incomplete":
            mappable_missing = [m for m in evaluation.missing if m in items and items[m].get("type") in MAPPABLE]
            if rnd < d.settings.critic_max_rounds and mappable_missing and unused_facts and llm_gaps:
                # Facts exist that no answer uses, and the critic says what's missing: one more mapping
                # pass with its hints. The status stays DOCS_IN_PROGRESS, so the router loops back.
                append(s, AuditRecord(actor=ACTOR, action="critique.loop", case_id=case_id,
                                      decision=f"round {rnd + 1}", details={"missing": mappable_missing}))
                return
            transition(s, case_id, S.DOCS_IN_PROGRESS, S.ESCALATED, ACTOR,
                       f"documentation incomplete ({'; '.join(evaluation.flags) or 'criteria undetermined'}): "
                       f"missing {', '.join(evaluation.missing) or 'qualifying evidence'}", event="escalated")
        elif any(f.startswith("time of need") for f in evaluation.flags):
            transition(s, case_id, S.DOCS_IN_PROGRESS, S.ESCALATED, ACTOR,
                       "; ".join(evaluation.flags), event="escalated")
        else:
            transition(s, case_id, S.DOCS_IN_PROGRESS, S.DRAFT_READY, ACTOR,
                       f"criteria: {evaluation.verdict}; {len(verified)} grounded answer(s); critic round {rnd}")


def _crit_status(rule_status: str) -> str:
    return {"met": "met", "not_met": "not_met"}.get(rule_status, "unclear")


# ---------------------------------------------------------------------- steps 11-12: assemble + validate

def assemble(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.DRAFT_READY:
            return
        q_url, pkg = _package(s, case_id)
        rows = s.execute(select(Answer).where(Answer.case_id == case_id,
                                              Answer.status.in_(("verified", "edited")))).scalars().all()
        answers = {a.link_id: a.answer for a in rows}
        origins = {a.link_id: answer_origin(a.method, a.status) for a in rows}
        version = (s.execute(select(func.max(PasBundle.version)).where(PasBundle.case_id == case_id)).scalar() or 0) + 1
        order_ref, cov_ref, payer_ref = case.order_ref, str(case.coverage_ref), case.payer_id
        service_code, expedited = case.service_code, case.priority == "expedited"
    now = d.clock()
    order = d.ehr.read_ref(order_ref)
    patient = d.ehr.read_ref(order["subject"]["reference"])
    role_ref = order.get("requester", {}).get("reference")
    if not role_ref or not role_ref.startswith("PractitionerRole/"):
        raise PermanentError("order requester must be a PractitionerRole")
    role = d.ehr.read_ref(role_ref)
    practitioner = d.ehr.read_ref(role["practitioner"]["reference"]) if role.get("practitioner") else None
    key = idempotency_key(case_id, version)
    qr = build_questionnaire_response(
        qr_id=f"qr-{key[:8]}-v{version}", questionnaire=pkg.questionnaire, answers=answers,
        patient_ref=patient["resourceType"] + "/" + patient["id"], author_ref=role_ref, coverage_ref=cov_ref, now=now,
        order_ref=order_ref, origins=origins)
    bundle = build_pas_bundle(
        case_id=case_id, version=version, base_url=d.settings.ehr_base_url, now=now, order=order,
        patient=patient, coverage=d.ehr.read_ref(cov_ref),
        payer_org=d.ehr.read_ref(payer_ref or d.settings.payer_org_ref),
        clinic_org=d.ehr.read_ref(d.settings.clinic_org_ref), practitioner_role=role, practitioner=practitioner,
        questionnaire_response=qr, service_code=service_code, expedited=expedited)
    with d.factory() as s, s.begin():
        if _load(s, case_id).status != S.DRAFT_READY:
            return
        report = validate_bundle(s, bundle, key=key, patient_ref=f"Patient/{patient['id']}",
                                 questionnaire_url=q_url, ehr_base_url=d.settings.ehr_base_url,
                                 structural=d.structural_validator)
        bundle_hash = content_hash(bundle)
        s.add(PasBundle(case_id=case_id, version=version, idempotency_key=key, bundle_json=bundle,
                        bundle_hash=bundle_hash, validation_report=report))
        append(s, AuditRecord(actor="service:assembler", action="bundle.built", case_id=case_id,
                              resource=f"bundle/v{version}", decision="valid" if report["ok"] else "invalid",
                              output_hash=bundle_hash, details={"local_errors": report["local_errors"],
                                                               "blocking": report["structural"]["blocking"]}))
        if report["ok"]:
            transition(s, case_id, S.DRAFT_READY, S.AWAITING_APPROVAL, ACTOR, f"bundle v{version} {bundle_hash[:12]}")
        else:
            errs = report["local_errors"] + report["structural"]["blocking"]
            transition(s, case_id, S.DRAFT_READY, S.ESCALATED, ACTOR,
                       f"bundle v{version} failed validation: {'; '.join(errs)[:800]}", event="escalated")


# ------------------------------------------------------------------------------- step 13: approval gate

def await_approval(d: Deps, case_id: uuid.UUID) -> None:
    def decided() -> str | None:
        with d.factory() as s:
            case = _load(s, case_id, lock=False)
            if case.status != S.AWAITING_APPROVAL:
                return "moved"
            b = latest_bundle(s, case_id)
            a = approval_for(s, b) if b else None
            return a.decision if a else None

    decision = decided()
    if decision is None:
        interrupt({"waiting_for": "approval", "case_id": str(case_id)})
        return  # resumed: the router re-reads the status, and we come back here if still undecided
    # The record may have changed between the reviewer's look and now (plan §8.5 scenario 7): check every
    # piece of evidence again, against the EHR as it is, before anything goes to the payer.
    drift = reverify(d, case_id) if decision == "approve" else []
    with d.factory() as s, s.begin():
        case = _load(s, case_id)
        if case.status != S.AWAITING_APPROVAL:
            return
        bundle = latest_bundle(s, case_id)
        appr = approval_for(s, bundle) if bundle else None
        if bundle is None or appr is None:
            return
        who = f"user:{appr.approver_sub}"
        if appr.decision == "approve" and drift:
            append(s, AuditRecord(actor="service:grounding", action="evidence.drift", case_id=case_id,
                                  resource=f"bundle/v{bundle.version}", decision="re-draft",
                                  input_hash=bundle.bundle_hash, details={"changes": drift}))
            transition(s, case_id, S.AWAITING_APPROVAL, S.DOCS_IN_PROGRESS, "service:grounding",
                       f"the record changed after approval ({'; '.join(drift)[:600]}); nothing was submitted, "
                       "re-drafting for a new review")
        elif appr.decision == "approve":
            transition(s, case_id, S.AWAITING_APPROVAL, S.SUBMITTING, who, f"approved bundle {appr.bundle_hash[:12]}")
            enqueue(s, TOPIC_COMMIT_SUBMIT, {"case_id": str(case_id), "bundle_id": str(bundle.id)},
                    dedupe_key=f"commit.submit:{bundle.id}")
        elif appr.decision == "request_changes":
            transition(s, case_id, S.AWAITING_APPROVAL, S.DOCS_IN_PROGRESS, who, appr.comments or "changes requested")
        elif appr.decision == "cancel":
            transition(s, case_id, S.AWAITING_APPROVAL, S.CANCELLED_BY_HUMAN, who, appr.comments or "cancelled")


def reverify(d: Deps, case_id: uuid.UUID) -> list[str]:
    """What changed in the record since the bundle's answers were grounded. Empty: nothing did.
    Note and resource evidence is re-read and re-checked; CQL answers are re-checked by fingerprinting
    the patient data the CQL ran on (a new or amended Observation or Condition changes it)."""
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        bundle = latest_bundle(s, case_id)
        answers = s.execute(select(Answer).where(Answer.case_id == case_id,
                                                 Answer.status.in_(("verified", "edited")))).scalars().all()
        ev_ids = {e for a in answers for e in a.evidence_ids}
        evs = s.execute(select(Evidence).where(Evidence.id.in_(ev_ids))).scalars().all() if ev_ids else []
        rows = [{"kind": e.kind, "source_ref": e.source_ref, "source_hash": e.source_hash,
                 "element_path": e.element_path, "value": e.value, "verified": e.verified, "id": e.id,
                 "quote": e.quote, "start_offset": e.start_offset, "end_offset": e.end_offset} for e in evs]
        patient_ref, cov_ref = str(case.patient_ref), case.coverage_ref
    if bundle is None:
        return ["no bundle"]
    out = []
    cql_hashes = {r["source_hash"] for r in rows if r["kind"] == "cql_result"}
    if cql_hashes and patient_data_hash(_patient_bundle(d.ehr, patient_ref, cov_ref)) not in cql_hashes:
        out.append("the patient's structured data changed since the payer's CQL answered")
    for r in rows:
        if r["kind"] != "cql_result":
            ok, why = verify_evidence(r, d.ehr)
            if not ok:
                out.append(why)
    return out


# ------------------------------------------------------------------------ steps 14-15: submit + track

def await_submission(d: Deps, case_id: uuid.UUID) -> None:
    if status_of(d.factory, case_id) == S.SUBMITTING:
        interrupt({"waiting_for": "commit_service", "case_id": str(case_id)})


def record_decision(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s, s.begin():
        case = _load(s, case_id)
        if case.status != S.SUBMITTED:
            return
        sub = s.execute(select(Submission).where(Submission.case_id == case_id, Submission.review_action.is_not(None))
                        .order_by(Submission.created_at.desc()).limit(1)).scalar()
        if sub is None:
            raise InvariantViolation(f"case {case_id} is SUBMITTED without a recorded payer response")
        if sub.review_action == "A1":
            transition(s, case_id, S.SUBMITTED, S.APPROVED, "service:pas", f"A1 certified, auth {sub.auth_number}")
        elif sub.review_action == "A3":
            transition(s, case_id, S.SUBMITTED, S.DENIED, "service:pas", "A3 not certified")
        elif sub.review_action != "A4":
            # Partial certification, modification, "not required" after CRD said it was: a person decides.
            transition(s, case_id, S.SUBMITTED, S.ESCALATED, "service:pas",
                       f"payer review action {sub.review_action} needs a human", event="escalated")
        else:
            window = timedelta(hours=72) if case.priority == "expedited" else timedelta(days=7)
            case.decision_due_at = case.decision_due_at or d.clock() + window  # set at submission
            transition(s, case_id, S.SUBMITTED, S.PENDED, "service:pas",
                       f"A4 pended; payer decision due by {case.decision_due_at.isoformat(timespec='minutes')}")
            enqueue(s, TOPIC_PAS_INQUIRE, {"case_id": str(case_id)}, dedupe_key=f"pas.inquire:{case_id}:0",
                    delay_seconds=d.settings.inquiry_interval_seconds)


def await_decision(d: Deps, case_id: uuid.UUID) -> None:
    if status_of(d.factory, case_id) == S.PENDED:
        interrupt({"waiting_for": "payer_decision", "case_id": str(case_id)})


# --------------------------------------------------------------------------------------- step 17: close

def close(d: Deps, case_id: uuid.UUID) -> None:
    with d.factory() as s, s.begin():
        case = _load(s, case_id)
        if case.status != S.APPROVED:
            return
        # The final decision may have come from $inquire (after A4), else from the submit response.
        auth = s.execute(select(Inquiry.auth_number).where(Inquiry.case_id == case_id, Inquiry.matched,
                                                           Inquiry.review_action == "A1")
                         .order_by(Inquiry.id.desc()).limit(1)).scalar() or s.execute(
            select(Submission.auth_number).where(Submission.case_id == case_id, Submission.review_action == "A1")
            .order_by(Submission.created_at.desc()).limit(1)).scalar()
        s.add(CaseEvent(case_id=case_id, from_status=S.APPROVED, to_status=S.APPROVED, event="ready_to_schedule",
                        actor=ACTOR, reason=f"authorization {auth}"))
        transition(s, case_id, S.APPROVED, S.CLOSED_APPROVED, ACTOR, f"authorization {auth}; scheduling notified")

# ---------------------------------------------------------------- step 16: appeal draft for a denial (A3)

def _denial_reason(s: Session, case_id: uuid.UUID) -> str:
    """The payer's own words, if its ClaimResponse gives any (disposition / item adjudication reasons)."""
    sub = s.execute(select(Submission).where(Submission.case_id == case_id, Submission.review_action == "A3")
                    .order_by(Submission.created_at.desc()).limit(1)).scalar()
    inq = s.execute(select(Inquiry).where(Inquiry.case_id == case_id, Inquiry.review_action == "A3")
                    .order_by(Inquiry.id.desc()).limit(1)).scalar()
    resp = (inq.response_json if inq else None) or (sub.response_json if sub else None) or {}
    texts: list[str] = []

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            if x.get("resourceType") == "ClaimResponse" and x.get("disposition"):
                texts.append(str(x["disposition"]))
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(resp)
    return "; ".join(dict.fromkeys(texts))[:500] or "not certified (no reason given)"


def draft_appeal(d: Deps, case_id: uuid.UUID) -> None:
    """Propose a reconsideration letter for a denied request whose documentation, by our own rules,
    meets the policy. Never sends anything; a person reviews, edits and sends it."""
    with d.factory() as s:
        case = _load(s, case_id, lock=False)
        if case.status != S.DENIED:
            return
        done = s.execute(select(CaseEvent.id).where(CaseEvent.case_id == case_id,
                                                    CaseEvent.event.in_(("appeal_drafted", "no_appeal")))).first()
        if done:
            return
        _, pkg = _package(s, case_id)
        answers = s.execute(select(Answer).where(Answer.case_id == case_id, Answer.status.in_(("verified", "edited")))
                            .order_by(Answer.link_id)).scalars().all()
        evidence = {e.id: e for e in s.execute(select(Evidence).where(Evidence.case_id == case_id)).scalars()}
        rnd = _llm_round(s, case_id) - 1
        critic_chunks = {c.criterion: list(c.chunk_ids) for c in s.execute(select(Critique).where(
            Critique.case_id == case_id, Critique.round == rnd, Critique.source == "llm",
            Critique.status == "met")).scalars()}
        reason = _denial_reason(s, case_id)
        order_ref, patient_ref = case.order_ref, str(case.patient_ref)
    order = d.ehr.read_ref(order_ref)
    order_date = _order_date(order, d.clock())
    verified = {a.link_id: a.answer for a in answers}
    evaluation = evaluate(verified, order_date, d.settings.test_recency_review_days)
    if evaluation.verdict != "qualifies":
        with d.factory() as s, s.begin():
            verdict = evaluation.verdict.replace("_", " ")
            s.add(CaseEvent(case_id=case_id, from_status=S.DENIED, to_status=S.DENIED, event="no_appeal", actor=ACTOR,
                            reason=f"no appeal drafted: by our own review the documentation {verdict} under "
                                   "NCD 240.2, so a letter would argue against the record"))
            append(s, AuditRecord(actor=ACTOR, action="appeal.not_drafted", case_id=case_id,
                                  decision=evaluation.verdict))
        return

    ps = Pseudonymiser(d.ehr.read_ref(patient_ref), order_date)
    items = {i["linkId"]: i for i in answerable(pkg.questionnaire)}
    ev_items: dict[str, str] = {}
    for a in answers:
        text = f"{items.get(a.link_id, {}).get('text') or a.link_id}: {value_of(a.answer)}"
        quotes = [evidence[e].quote for e in a.evidence_ids if e in evidence and evidence[e].kind == "text_span"]
        text += "".join(f' (note: "{q}")' for q in quotes if q) if quotes else " (from the chart)"
        ev_items[f"E{len(ev_items) + 1}"] = ps.apply(text).text
    met = [r for r in evaluation.results if r.status == "met"]
    pol_items: dict[str, dict[str, str]] = {}
    with d.factory() as s:
        for r in met:
            chunk_ids = critic_chunks.get(r.criterion) or [h.id for h in policy_search(
                s, critic.QUERIES.get(r.criterion, [r.criterion]), k=1)]
            for cid in chunk_ids[:2]:
                ch = s.get(PolicyChunk, cid)
                if ch and not any(v["text"] == ch.text[:900] for v in pol_items.values()):
                    pol_items[f"P{len(pol_items) + 1}"] = {"section": f"{ch.doc_id} {ch.section}",
                                                            "text": ch.text[:900]}
    criteria = [{"criterion": r.criterion, "requirement": CRITERIA.get(r.criterion, r.criterion), "finding": r.why}
                for r in met]
    try:
        result = _llm(d).complete(
            role=appeal.ROLE, prompt_version=appeal.PROMPT_VERSION, system=appeal.SYSTEM,
            user=appeal.user_message({"review_action": "A3 (not certified)", "payer_reason": ps.apply(reason).text},
                                     criteria, ev_items, pol_items),
            schema=appeal.AppealDraft, case_id=case_id, phi_identifiers=ps.identifiers(),
            check=appeal.check_against(ev_items, pol_items))
    except PermissionDenied:
        raise
    except PermanentError as e:  # no valid draft: a person writes the appeal
        with d.factory() as s, s.begin():
            s.add(CaseEvent(case_id=case_id, from_status=S.DENIED, to_status=S.DENIED, event="no_appeal", actor=ACTOR,
                            reason="the drafted appeal failed its checks; a person writes it"))
            append(s, AuditRecord(actor="agent:" + appeal.ROLE, action="appeal.drafting_failed", case_id=case_id,
                                  decision="no draft", details={"error": str(e)[:500]}))
        return
    with d.factory() as s, s.begin():
        if _load(s, case_id).status != S.DENIED:
            return
        s.add(AppealDraftRow(id=uuid.uuid4(), case_id=case_id, llm_call_id=result.call_id,
                             draft_json=result.value.model_dump(mode="json"), items_json={**ev_items, **pol_items}))
        s.add(CaseEvent(case_id=case_id, from_status=S.DENIED, to_status=S.DENIED, event="appeal_drafted",
                        actor="agent:" + appeal.ROLE, reason=f"{len(result.value.paragraphs)} paragraphs"))
        draft = result.value.model_dump(mode="json")
        append(s, AuditRecord(actor="agent:" + appeal.ROLE, action="appeal.drafted", case_id=case_id,
                              decision="draft (not sent)", output_hash=content_hash(draft),
                              details={"model": result.model,
                                       "cites": sorted({c for p in result.value.paragraphs for c in p.cites})}))
        transition(s, case_id, S.DENIED, S.APPEAL_DRAFTED, ACTOR,
                   "appeal letter drafted for a person to review, edit and send (nothing was sent)")

