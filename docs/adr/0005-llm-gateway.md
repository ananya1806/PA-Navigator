# ADR 0005: Our own thin LLM gateway instead of LiteLLM

**Status:** accepted (replaces "LiteLLM gateway" in the Phase 3 plan)

## Context
Three roles call language models: the Quarantined Extractor, the Answer Mapper and the Policy Critic.
The plan called for LiteLLM to give us model aliases, fallbacks, caching and cost logging. In
practice we need a few more things, and they decide the design:

1. **A hard PHI gate.** Free tiers (Gemini, Groq) may use inputs for training. Every call must be
   refused, not just logged, if the outgoing text contains a patient identifier.
2. **Replay as a first-class mode.** Evals and CI must re-run without keys or network, and a resumed
   case must not pay twice for the same call. In replay mode a missing answer must be an error,
   never a silent live call.
3. **Validation that includes our semantic checks**, with one repair attempt that shows the model its
   own errors, and a clear split between "every model is down" (transient: retry later) and "no
   model gave a valid answer" (permanent: a person takes the case).
4. **Everything in Postgres**, next to the case it belongs to, so the audit trail and the cost per
   case are one query away.

## Decision
`navigator.llm.gateway.LlmGateway`, about 250 lines, with no LLM SDK:

- Providers are reached through their **OpenAI-compatible** chat endpoints (Gemini, Groq, Ollama) with
  plain `httpx`. Structured output uses `json_schema` where the provider supports it and
  `json_object` otherwise; the schema is also in the system prompt, with `$ref`s inlined.
- Routes are `provider/model` lists per role (`NAV_LLM_ROUTES`), tried in order. Rate limits, 5xx,
  timeouts and refused requests move to the next route.
- Calls are keyed by `(role, prompt_version, sha256(system, user, schema))`. A recorded valid answer
  is reused. Changing a prompt means bumping its version, so stale answers can't replay.
- Output must parse into the role's Pydantic model (`extra="forbid"`) and pass the caller's checks.
  `soft_check` lets a caller that re-checks every item itself (the extractor) keep a well-formed answer
  after its repair attempt, instead of losing every good fact over one bad one.
- Every attempt, including failures, is a row in `llm_calls`: request, raw response, parsed value,
  status, tokens, latency and list-price cost.
- `offline/rules-v2` (v1 until Phase 6, when its placeholder critic was replaced) is an in-process, rule-based stand-in, used only when a route names it. It lets the
  Phase 2 check and the eval harness run without keys. It never counts as a model evaluation.

## Alternatives
- **LiteLLM:** covers aliases, fallback and cost, but brings a large dependency tree into a
  PHI-adjacent process. Its cache is keyed on the request, not on our role and prompt version. We
  would still have to write the PHI gate, replay-only mode, semantic validation and repair around it.
- **Provider SDKs (google-genai, groq):** two SDKs with different structured-output APIs, for what is
  one HTTP call.
- **LangChain chat models:** the same, plus abstractions we don't use.

## Consequences
- Adding a provider means an OpenAI-compatible endpoint and a key. Most providers already have one.
- Cost is list price from `NAV_LLM_PRICES`, not billing data. On free tiers it shows what the same
  run would cost on a paid tier.
- The production path (a paid model under a BAA with zero data retention) is a route change. The PHI
  gate stays, since pseudonymised input is still the safer default.
