# CQL sidecar

Evaluates the payer's DTR CQL (shipped as ELM JSON in the questionnaire package) against a patient
bundle the worker fetched read-only. `POST /evaluate {libraries, main, patientBundle, parameters}`
returns `{results: {expressionName: value}}`.

Why a separate process: this is code written by someone else (the payer). It runs with no
credentials, no database access and, in the compose setup, no outbound network. Each evaluation
runs in a worker thread with a memory cap and a time limit; a runaway library is reported as `422`
(the payer's logic failed, don't retry) while an unreachable sidecar surfaces as a transient error
(retry).

`FHIRHelpers-4.0.1.json` is the official FHIRHelpers, compiled to ELM by the same translator the pinned
reference payer ships (cql-to-elm 4.4.0): regenerate with `scripts/cqlc.sh infra/cql-sidecar --fhirhelpers`.
Payer DTR packages `include FHIRHelpers` but don't ship it, so the sidecar supplies it. (Phase 2 used a
hand-written minimal version; Phase 3's own libraries need the real implicit conversions.)

Run locally: `npm ci && node server.js` (binds 127.0.0.1:8090), or `docker compose --profile cql up`.
