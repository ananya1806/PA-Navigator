# ADR 0003: Cedar for authorizing agent tool calls

**Status:** accepted; enforced since Phase 4 (`policies/`, `navigator.gateway.policy`). See
[phase4-findings.md](../phase4-findings.md) for what implementing it taught us.

## Context
Agents call tools (read patient data, search policy text, propose answers). We need a single place that
decides "may this principal do this action on this resource, given this context", that a reviewer can
read without reading Python, and that defaults to deny.

## Decision
All tool calls pass through the Tool Gateway, which asks a Cedar policy set (via `cedarpy`) before
running the tool. Cedar's semantics fit: default deny, `forbid` always beats `permit`, and policies can
be statically analysed. Decisions and the matching policy IDs are written to the audit log.

## Alternatives
- **OPA/Rego:** capable, but more verbose and Turing-complete-ish; harder to analyse.
- **`if` statements in code:** not auditable as policy and easy to bypass by adding a new code path.

## Consequences
- Agents never hold credentials; the gateway injects scope (case ID, patient ID) so a model cannot
  ask for another patient's data even if prompted to.
- Policy files are versioned with the code and tested like code (`tests/unit/test_cedar_policies.py`
  has allow and deny cases for every policy, and fails if a new policy has none).
- The same engine decides for people (`case.decide`, `autonomy.set`, `audit.view`), the Commit
  Service (`pas.submit`) and every model call (`llm.complete`: kill switch and budget), not only for
  agent tool calls.
