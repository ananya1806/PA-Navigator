# ADR 0001: Workflow first, agents inside the steps

**Status:** accepted

## Context
A prior-authorization request has a fixed legal shape: find out whether PA is needed (CRD), collect the
payer's documentation (DTR), submit (PAS), and track the decision. Published agent benchmarks on
admin workflows put end-to-end success for the best models in the 28–36% range. A design where a model
decides the control flow inherits that failure rate.

## Decision
The case is driven by an explicit state machine (implementation plan §3.1). Deterministic code owns
control flow, all I/O, validation and every state change. LLMs appear in 4 of 17 steps, and only where
the input is unstructured (clinical notes, policy text) or the output is prose (appeal letters).
Agents **propose**; the Commit Service **commits**.

## Consequences
- The whole CRD → DTR → PAS loop runs with stub LLMs (Phase 2 exit criterion), so the workflow is
  testable without a model and its correctness never depends on one.
- Terminal outcomes (`DENIED`, `CLOSED_NO_PA`, `CANCELLED_*`) can only come from payer responses,
  deterministic parsing, or humans. This is an invariant checked in tests.
- Less "autonomy" to show off. That is the point: this is what a regulated buyer will accept.
