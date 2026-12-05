# ADR 0006: Park work during a dependency outage instead of retrying it

**Status:** accepted (Phase 5)

## Context
The outbox retries a failed message with backoff and dead-letters it after `outbox_max_attempts`
(8). That's right for a message that fails on its own: a malformed payload, a bug, a flaky call.
It's wrong when the payer or every model route is down. Every waiting case burns an attempt on each
retry, and an outage of an hour dead-letters all of them. Each one then needs a person to find it
and restart it, for an outage that wasn't the case's fault. Plan §8.5 scenario 1 asks for "circuit
opens → cases park → auto-resume", and scenario 5 for "both 429 → case parks with `llm_quota`".

## Decision
- A **circuit breaker** per dependency (`payer/http.py`): after 3 consecutive transient failures it
  opens for a cooldown (30 s) and fails calls at once; then one trial call goes through. A 4xx is the
  request's fault, so it doesn't count against the dependency.
- An outage is a distinct error, **`Unavailable(dependency)`** (a TransientError subclass): an open
  circuit, or every model route rate-limited.
- The worker **parks** an `Unavailable` message: back in the queue until the dependency's retry
  time, with the attempt its claim counted given back (`outbox.park`). Ordinary transient errors still
  spend attempts, so a genuinely broken message still dead-letters.
- The case shows why it waits: `sub_status` = `payer_unavailable` / `llm_quota`, plus one
  "parked" event on its timeline per outage (not one per retry).
- The Commit Service checks the breaker **before** it records a submit attempt, so an outage never
  leaves an "outcome unknown" attempt for a request that was never sent.

## Alternatives
- **Raise `outbox_max_attempts`:** delays the dead-lettering, doesn't prevent it, and also delays
  dead-lettering genuinely broken messages.
- **Pause the whole worker while the payer is down:** stops unrelated work too (intake, LLM-only
  steps, cases waiting on people).
- **A breaker shared across processes (in Postgres):** each process learns about an outage after 3
  failures anyway; not worth a shared state table at this scale.

## Consequences
- Verified live (chaos scenario 1): 2 minutes of payer outage, 1 attempt spent, nothing dead-lettered,
  the case resumed by itself shortly after recovery, and the payer holds exactly one Claim.
- A dependency that never recovers keeps cases parked indefinitely. The SLA sweep still escalates
  submitted cases at their deadline. Cases parked before submission show `payer_unavailable` in the
  queue; alerting on long-parked cases is future operations work.
