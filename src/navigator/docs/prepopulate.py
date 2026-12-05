"""Step 6: CQL pre-population.

The payer's libraries run in the sidecar against a patient bundle we fetched read-only. Each answer
it produces is stored with a `cql_result` evidence row naming the library, the expression and the hash
of the exact data it ran on, so a reviewer can rebuild it. Items the CQL can't answer (unsupported
expression language, null result, type mismatch) are left for the documentation step.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from navigator.cql_client import CqlClient
from navigator.docs.questionnaire import answerable, initial_expression, to_answer
from navigator.errors import PermanentError
from navigator.fhir.canonical import content_hash

log = logging.getLogger(__name__)


@dataclass
class ProposedAnswer:
    link_id: str
    answer: list[dict[str, Any]]
    method: str                       # cql | llm | human
    evidence: list[dict[str, Any]]    # evidence rows to insert (kind, source_ref, ...)
    confidence: float | None = None
    evidence_ids: list[uuid.UUID] = field(default_factory=list)  # existing evidence rows (e.g. note facts)


@dataclass
class PrepopResult:
    answers: list[ProposedAnswer] = field(default_factory=list)
    unanswered: dict[str, str] = field(default_factory=dict)  # linkId -> why


def patient_data_hash(bundle: dict[str, Any]) -> str:
    """Fingerprint of the patient data the CQL ran on, independent of the order the EHR returned it.
    Re-verification before submit recomputes it: any added or amended resource changes it."""
    entries = sorted((e.get("resource") or {} for e in bundle.get("entry", [])),
                     key=lambda r: (str(r.get("resourceType")), str(r.get("id"))))
    return content_hash({"entry": entries})


def prepopulate(questionnaire: dict[str, Any], libraries: dict[str, dict[str, Any]],
                library_ids: dict[str, str], patient_bundle: dict[str, Any], cql: CqlClient) -> PrepopResult:
    result = PrepopResult()
    bundle_hash = patient_data_hash(patient_bundle)
    evaluated: dict[str, dict[str, Any] | None] = {}

    for item in answerable(questionnaire):
        link = item["linkId"]
        expr = initial_expression(item)
        if expr is None:
            result.unanswered[link] = "no initialExpression"
            continue
        if expr.language != "text/cql-identifier" or not expr.library:
            result.unanswered[link] = f"expression language {expr.language} not evaluated in Phase 2"
            continue
        if expr.library not in libraries:
            result.unanswered[link] = f"library {expr.library} not in the DTR package"
            continue
        if expr.library not in evaluated:
            try:
                others = [elm for k, elm in libraries.items() if k != expr.library]
                evaluated[expr.library] = cql.evaluate([libraries[expr.library], *others],
                                                       library_ids[expr.library], patient_bundle)
            except PermanentError as e:
                # The payer's logic failed or ran away (the sidecar reports both as 422): those items
                # fall through to the documentation step. A sidecar *outage* is a TransientError and
                # propagates, so the step is retried instead of silently losing answers.
                log.warning("CQL evaluation failed for %s: %s", expr.library, e)
                evaluated[expr.library] = None
        values = evaluated[expr.library]
        if values is None:
            result.unanswered[link] = "CQL evaluation failed"
            continue
        answer = to_answer(item, values.get(expr.expression))
        if answer is None:
            result.unanswered[link] = f"{expr.expression} returned no usable value"
            continue
        result.answers.append(ProposedAnswer(link, answer, "cql", [{
            "id": uuid.uuid4(), "kind": "cql_result", "source_ref": f"{expr.library}#{expr.expression}",
            "source_hash": bundle_hash, "element_path": expr.expression,
            "value": values.get(expr.expression), "verified": True,
        }], 1.0))
    return result
