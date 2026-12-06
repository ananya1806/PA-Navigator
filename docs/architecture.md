# Architecture

Four views: who PA Navigator talks to, which processes run, how a case moves, and where language
models sit in that flow. Design rationale is in the [implementation plan](implementation-plan.md) and
the [ADRs](adr/).

## 1. Context

```mermaid
flowchart LR
  subgraph clinic["Clinic"]
    EHR["EHR (FHIR R4)<br/>HAPI in development"]
    Staff["Clinicians · PA coordinators<br/>admins · auditors"]
  end
  subgraph nav["PA Navigator"]
    API["API + reviewer console"]
    WK["Case worker"]
    CS["Commit Service"]
  end
  Payer["Health plan<br/>Da Vinci CRD · DTR · PAS<br/>(HL7 br-payer in development)"]
  KC["Keycloak (OIDC)"]
  LLM["Gemini<br/>(pseudonymised text only)"]

  EHR -->|"order signed: subscription webhook (a hint)"| API
  WK -->|"read only: order, patient, coverage, notes, results"| EHR
  WK -->|"CRD order-sign · DTR questionnaire package"| Payer
  CS -->|"PAS $submit · $inquire"| Payer
  WK -->|"extract · map · critique · draft appeal"| LLM
  Staff -->|"review, acknowledge, approve"| API
  API --> KC
```

The Navigator never writes clinical data to the EHR, and only the Commit Service writes to the payer.

## 2. Processes and stores

```mermaid
flowchart TB
  subgraph pg["Postgres (the source of truth)"]
    T["cases · answers · evidence · bundles · approvals · submissions"]
    O["outbox (SKIP LOCKED, leases, dead letters)"]
    A["audit_log (append-only, hash-chained)"]
    CK["LangGraph checkpoints"]
    L["llm_calls (requests, responses, cost; replay)"]
  end
  API["API + console<br/>webhooks · reviewer API · OIDC login"] -->|"enqueue hints, record approvals"| O
  W["Case worker<br/>intake · workflow graph · $inquire poller · SLA sweep"] -->|claims| O
  W --> CK
  CSV["Commit Service<br/>(claims commit.* only)"] -->|claims| O
  W --- TG["Tool Gateway + Cedar"]
  W --- LG["LLM gateway<br/>PHI gate · replay · routing · validation · budget"]
  CSV --- CED["Cedar: pas.submit only with a matching approval"]
  SC["CQL sidecar (Node)<br/>runs the payer's CQL, no network"]
  W --> SC
```

Every step is an outbox message handled in a transaction with its side effects, so a crash anywhere
resumes cleanly ([ADR 0002](adr/0002-postgres-outbox.md)); an outage parks work instead of burning
retries ([ADR 0006](adr/0006-park-on-outage.md)).

## 3. A case's life

```mermaid
stateDiagram-v2
  [*] --> RECEIVED: order signed
  RECEIVED --> ELIGIBILITY_CHECKED
  ELIGIBILITY_CHECKED --> REQUIREMENTS_KNOWN: CRD
  REQUIREMENTS_KNOWN --> CLOSED_NO_PA: no PA needed
  REQUIREMENTS_KNOWN --> DOCS_IN_PROGRESS: PA needed
  DOCS_IN_PROGRESS --> DRAFT_READY: criteria evaluated, answers grounded
  DRAFT_READY --> AWAITING_APPROVAL: bundle built + validated
  AWAITING_APPROVAL --> SUBMITTING: approved (hash-bound), evidence re-verified
  AWAITING_APPROVAL --> DOCS_IN_PROGRESS: changes requested / record changed
  AWAITING_APPROVAL --> CANCELLED_BY_HUMAN
  SUBMITTING --> SUBMITTED: Commit Service only
  SUBMITTED --> APPROVED: A1
  SUBMITTED --> PENDED: A4
  SUBMITTED --> DENIED: A3
  PENDED --> APPROVED: $inquire
  PENDED --> DENIED: $inquire
  DENIED --> APPEAL_DRAFTED: letter proposed (never sent)
  APPROVED --> CLOSED_APPROVED
  note right of DOCS_IN_PROGRESS: any state but a closed one can go to ESCALATED (a person takes over)
```

The status lives in Postgres and every change goes through one compare-and-set function that enforces
the invariants: only the Commit Service records a submission, only an approval whose hash matches the
stored bundle opens SUBMITTING, and no model can move a case to an outcome.

## 4. Filling the questionnaire

```mermaid
flowchart LR
  Q["Payer questionnaire<br/>(DTR package)"] --> CQL["Payer CQL in the sidecar<br/>fills what the chart answers"]
  N["Notes"] --> PS["Pseudonymise"] --> SC2["Injection scan"] --> EX["Extractor (model)<br/>typed facts + quotes"]
  EX --> FN["Fences: quote found · states the value ·<br/>not in a flagged passage · context stated"]
  FN --> MAP["Mapper (model)<br/>answers citing facts"] --> CHK["Answer checks"]
  CQL --> GR["Grounding re-reads every source<br/>+ note-vs-chart conflicts"]
  CHK --> GR --> CR["Criteria (deterministic) decide<br/>Critic (model) explains, cites policy"]
  CR -->|"facts unused and items missing"| MAP
  CR --> B["PAS bundle → validated → console"]
```

The model that reads untrusted text has no tools; the models with more reach never read untrusted
text, and everything any of them says is checked against the source before it counts.
