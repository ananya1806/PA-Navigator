# ADR 0002: Postgres transactional outbox instead of Redis or Kafka

**Status:** accepted

## Context
Every state change produces follow-up work (call the payer, run the next step, notify a human). If the
state change and the "do this next" message are stored in different systems, a crash between the two
writes loses an event or creates a phantom one.

## Decision
Events are rows in an `outbox` table, written in the **same transaction** as the state change.
Workers claim rows with `UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED)` and a lease
(`locked_until`). Completion is a compare-and-set on `locked_by`, so a worker that lost its lease
cannot mark someone else's message done (`LeaseLost`). Failures back off exponentially with full
jitter; after `outbox_max_attempts` (or on a permanent error) the message moves to `dead_letters` and
an audit row is written.

Delivery is at-least-once; effects are exactly-once because every handler is idempotent:
`dedupe_key UNIQUE` on the outbox, `order_ref UNIQUE` on cases, and handlers that re-read the source
of truth instead of trusting the payload.

## Consequences
- One datastore to run, back up and secure on an 8 GB laptop.
- Throughput is bounded by Postgres, which is many orders of magnitude above PA volumes.
- Found during build: `rowcount` is `-1` for `INSERT … ON CONFLICT DO NOTHING` under psycopg 3, so
  dedupe checks use `RETURNING id` instead. Covered by tests.
