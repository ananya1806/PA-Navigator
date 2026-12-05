"""The case graph (LangGraph).

Routing is status-driven: after every node the router reads the case status from Postgres and picks
the node that owns that status. So the database is the single source of truth, the graph can always
be (re)started from START for any case, and a human moving a case (e.g. ESCALATED -> DOCS_IN_PROGRESS)
needs no graph surgery. The documentation steps (5-10) run as a fixed chain so each one is its own
checkpoint.

    START -> route -> eligibility | requirements | fetch_package -> prepopulate -> gather_evidence
                      -> map_answers -> verify_grounding -> critique | assemble | await_approval
                      | await_submission | record_decision | await_decision | close | END

critique may leave the case in DOCS_IN_PROGRESS for another mapping round (bounded); the router then
sends it back to the head of the chain.
"""
from __future__ import annotations

import uuid
from collections.abc import Hashable

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from navigator.db.models import CaseStatus as S
from navigator.workflow import nodes as n

GRAPH_VERSION = "phase5.v1"  # phase5: draft_appeal for DENIED

OWNER = {
    S.RECEIVED: "eligibility",
    S.ELIGIBILITY_CHECKED: "requirements",
    S.DOCS_IN_PROGRESS: "fetch_package",
    S.DRAFT_READY: "assemble",
    S.AWAITING_APPROVAL: "await_approval",
    S.SUBMITTING: "await_submission",
    S.SUBMITTED: "record_decision",
    S.PENDED: "await_decision",
    S.APPROVED: "close",
    S.DENIED: "draft_appeal",
}
# Statuses with no automated next step end the run: terminal states, ESCALATED and APPEAL_DRAFTED
# (a person reviews the letter). draft_appeal always ends the run: a case it leaves DENIED (no
# appeal warranted) must not route straight back into it.

STEPS = [
    ("eligibility", n.check_eligibility),
    ("requirements", n.discover_requirements),
    ("fetch_package", n.fetch_package),
    ("prepopulate", n.prepopulate_answers),
    ("gather_evidence", n.gather_evidence),
    ("map_answers", n.map_answers),
    ("verify_grounding", n.verify_grounding),
    ("critique", n.critique),
    ("assemble", n.assemble),
    ("await_approval", n.await_approval),
    ("await_submission", n.await_submission),
    ("record_decision", n.record_decision),
    ("await_decision", n.await_decision),
    ("close", n.close),
    ("draft_appeal", n.draft_appeal),
]
CHAIN = ["fetch_package", "prepopulate", "gather_evidence", "map_answers", "verify_grounding", "critique"]


def build_graph(deps: n.Deps, checkpointer: BaseCheckpointSaver[str] | None = None) -> CompiledStateGraph:  # type: ignore[type-arg]
    def route(state: n.CaseState) -> str:
        status = n.status_of(deps.factory, uuid.UUID(state["case_id"]))
        return OWNER.get(status, END)

    g = StateGraph(n.CaseState)
    for name, fn in STEPS:
        g.add_node(name, n.guarded(name, deps, fn))  # type: ignore[call-overload]
    targets: dict[Hashable, str] = {v: v for v in OWNER.values()}
    targets[END] = END
    g.add_conditional_edges(START, route, targets)
    for a, b in zip(CHAIN, CHAIN[1:], strict=False):
        g.add_edge(a, b)
    for name, _ in STEPS:
        if name in CHAIN[:-1]:
            continue
        if name == "draft_appeal":
            g.add_edge(name, END)
            continue
        g.add_conditional_edges(name, route, targets)
    return g.compile(checkpointer=checkpointer)
