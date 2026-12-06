"""Runtime configuration. Every value can be overridden by an NAV_* environment variable or .env."""
from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NAV_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://navigator:navigator@localhost:5432/navigator"
    ehr_base_url: str = "http://localhost:8080/fhir"
    payer_base_url: str = "http://localhost:8081"
    # Address at which the EHR (inside docker) can reach our webhook on the host.
    public_base_url: str = "http://host.docker.internal:8000"
    webhook_secret: str = "change-me"  # noqa: S105 - dev default, overridden via .env
    # --- People (Phase 4): Keycloak OIDC. The API trusts access tokens from this issuer with this audience.
    oidc_issuer: str = "http://localhost:8180/realms/pa-navigator"
    oidc_audience: str = "pa-navigator"
    # Where this process reaches Keycloak server-to-server (signing keys, code exchange). Defaults to the
    # issuer; in Docker the browser uses localhost:8180 while containers use http://keycloak:8180/...
    oidc_internal_url: str | None = None
    oidc_client_id: str = "pa-console"
    oidc_client_secret: SecretStr = SecretStr("")  # must match the pa-console client in infra/keycloak
    console_base_url: str = "http://localhost:8000"
    # Signs the console's session cookie. Any long random value; changing it logs everyone out.
    console_session_secret: SecretStr = SecretStr("dev-console-session-secret-change-me")
    # The console's "approve" enables only after this many seconds on a case with flagged items is a
    # monitored metric (plan §6.6), not a block: approvals faster than this are flagged in the audit log.
    fast_approval_seconds: int = 20
    # Tracing (navigator.telemetry): none | console | otlp (Langfuse's OTLP endpoint, your own account).
    # Spans are redacted (attribute allowlist + PHI pattern scrub) before any exporter sees them.
    otel_exporter: str = "none"
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    # The payer's PAS Subscription (pended-decision notifications) calls /webhooks/payer with this header.
    payer_webhook_secret: SecretStr = SecretStr("change-me-payer")
    clinic_npi: str = "1144221847"  # our organization's NPI: the payer filters notifications by it
    # SLA sweep (plan §5.5): how often the worker checks submitted/pended cases against their due time.
    sla_sweep_interval_seconds: float = 60.0
    # HCPCS codes we automate. Anything else is ignored at intake.
    watched_service_codes: list[str] = Field(default_factory=lambda: ["E0424", "E0431"])

    cql_sidecar_url: str = "http://127.0.0.1:8090"
    # Our identity towards the payer (synthetic clinic; NPI passes the Luhn check).
    clinic_org_ref: str = "Organization/nav-clinic-1"
    payer_org_ref: str = "Organization/nav-payer-00001"

    http_timeout_seconds: float = 15.0
    # Circuit breaker on payer calls (payer/http.py): open after this many consecutive failures, this long.
    payer_circuit_threshold: int = 3
    payer_circuit_cooldown_seconds: float = 30.0
    payer_submit_timeout_seconds: float = 30.0
    # How the Commit Service authenticates to the payer: none (the reference payer) or smart (SMART Backend
    # Services, payer/smart.py; key from `scripts/smart_keys.py`, never committed).
    payer_auth: str = "none"
    payer_client_id: str = ""
    payer_smart_key: str = "infra/payer-auth/smart-key.pem"
    payer_smart_scope: str = "system/Claim.c system/ClaimResponse.r"
    # A $submit whose outcome we could not learn is reconciled with $inquire before any resubmission;
    # after this many inconclusive attempts the case is escalated instead.
    max_submit_attempts: int = 3
    # How this payer's review action codes map to X12 meanings (see payer/pas.py).
    payer_crd_profile: str = "davinci-br-payer"  # payer/crd.py CRD_PROFILES
    payer_review_action_profile: str = "davinci-br-payer"
    inquiry_interval_seconds: float = 30.0
    # --- LLM roles (Phase 3). Routes are tried in order; see llm/gateway.py and ADR 0005.
    llm_mode: str = "live"  # live | replay (replay: recorded answers only, a miss is an error)
    llm_reuse: str = "global"  # global | case: which recorded answers a live call may reuse (llm/gateway.py)
    llm_routes: dict[str, list[str]] = Field(default_factory=lambda: {
        # Checked 2026-12-05: gemini-2.5-* is closed to new keys; 3.5-flash-lite is the fast fallback.
        # Checked 2026-12-06: Groq retired llama-3.3-70b-versatile for free accounts on 2026-08-16 and
        # recommends openai/gpt-oss-120b.
        "default": ["gemini/gemini-3.5-flash", "gemini/gemini-3.5-flash-lite", "groq/openai/gpt-oss-120b"]})
    gemini_api_key: SecretStr | None = None
    groq_api_key: SecretStr | None = None
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    ollama_base_url: str = "http://localhost:11434/v1"
    # USD per 1M tokens (input, output) for cost reporting only. Check the providers' price pages; a model
    # missing here is logged with tokens but no cost (we don't guess prices).
    llm_prices: dict[str, tuple[float, float]] = Field(default_factory=lambda: {
        "gemini-2.5-flash": (0.30, 2.50), "gemini-2.5-flash-lite": (0.10, 0.40)})
    # Keys the data-marking delimiters around untrusted documents (unpredictable to a document author).
    llm_marker_secret: SecretStr = SecretStr("dev-marker-secret")
    # Policy retrieval: "fts" (Postgres keyword search, no provider needed) or an embedding route.
    policy_embedding_route: str | None = None  # e.g. "gemini/gemini-embedding-001"
    critic_max_rounds: int = 3
    # A qualifying test older than this (days before the order) is a time-of-need question for a
    # person: NCD 240.2 sets no fixed outpatient window, so this is a local review threshold.
    test_recency_review_days: int = 60

    outbox_lease_seconds: int = 60
    outbox_max_attempts: int = 8
    worker_poll_interval_seconds: float = 0.5


@lru_cache
def get_settings() -> Settings:
    return Settings()
