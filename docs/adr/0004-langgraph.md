# ADR 0004: LangGraph for the case workflow

**Status:** accepted

## Context
A case runs for days, pauses for a human approval, waits on a payer, and must survive a worker crash
at any point without redoing side effects.

## Decision
Use LangGraph `StateGraph` with a Postgres checkpointer. Each node is a step from §3.2; node
boundaries are checkpoints. Human approval waits are `interrupt()` calls resumed by an outbox event,
so nothing waits in memory. `cases.graph_version` pins the graph a case started on.

The case **status** in Postgres stays the source of truth; the checkpoint holds working state only.
External side effects (payer submit) are not done by graph nodes directly but by the Commit Service,
which checks the approval hash and uses query-before-retry (§5.3).

## Alternatives
- **Temporal:** stronger durability guarantees, but another heavy service on an 8 GB machine.
- **CrewAI / free-form agent loops:** weak determinism, control flow decided by a model.
- **Plain code:** viable; we would rebuild checkpointing and human-in-the-loop resume ourselves.

## Consequences
- Kill-the-worker test is a CI test: the case resumes from the last completed node.
- Renaming nodes is a migration concern (pending interrupts are keyed by node name).
- Checkpoints must be written with `durability="sync"`. The default (async) lost the last node's
  checkpoint when the worker was hard-killed (found by the Phase 2 kill test).
- Routing reads the case status from Postgres after every node, so the database stays the source of
  truth and any case can be re-run from START safely.
