"""Initial schema: every table from implementation-plan §4.

Written as explicit SQL so the schema is reviewable in one place. The CHECK constraints and the
audit-log immutability trigger are part of the safety design, not decoration.

Revision ID: 0001
Revises:
"""
from alembic import op

revision = "0001"
down_revision = None

CASE_STATUSES = (
    "RECEIVED", "ELIGIBILITY_CHECKED", "REQUIREMENTS_KNOWN", "CLOSED_NO_PA", "DOCS_IN_PROGRESS",
    "DRAFT_READY", "AWAITING_APPROVAL", "SUBMITTING", "SUBMITTED", "PENDED", "APPROVED", "DENIED",
    "APPEAL_DRAFTED", "CLOSED_APPROVED", "CANCELLED_BY_HUMAN", "ESCALATED",
)


def upgrade() -> None:
    statuses = ", ".join(f"'{s}'" for s in CASE_STATUSES)
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(f"""
    -- ---------- core domain ----------
    CREATE TABLE cases (
        id uuid PRIMARY KEY,
        order_ref text NOT NULL UNIQUE,          -- one case per order; revisions are events, not new cases
        order_version text NOT NULL,
        patient_ref text,
        coverage_ref text,
        payer_id text,
        service_code text NOT NULL,
        status text NOT NULL CHECK (status IN ({statuses})),
        sub_status text,
        graph_version text,
        priority text NOT NULL DEFAULT 'standard' CHECK (priority IN ('standard', 'expedited')),
        decision_due_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX cases_status_idx ON cases (status);

    CREATE TABLE case_events (
        id bigserial PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        from_status text,
        to_status text,
        event text NOT NULL,
        actor text NOT NULL,                     -- agent:<role> | service:<name> | user:<sub>
        reason text,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX case_events_case_idx ON case_events (case_id, id);

    CREATE TABLE crd_results (
        id bigserial PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        request_json jsonb NOT NULL,
        response_json jsonb NOT NULL,
        parsed jsonb NOT NULL,
        hash text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE dtr_packages (
        id bigserial PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        questionnaire_url text NOT NULL,
        bundle_json jsonb NOT NULL,
        hash text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE evidence (
        id uuid PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        kind text NOT NULL CHECK (kind IN ('fhir_element', 'text_span', 'cql_result')),
        source_ref text NOT NULL,
        source_hash text NOT NULL,
        element_path text,
        quote text,
        start_offset int,
        end_offset int,
        value jsonb,
        verified boolean NOT NULL DEFAULT false,
        verified_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK (kind <> 'text_span' OR (quote IS NOT NULL AND start_offset IS NOT NULL AND end_offset IS NOT NULL)),
        CHECK (kind <> 'fhir_element' OR element_path IS NOT NULL)
    );

    CREATE TABLE answers (
        id bigserial PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        link_id text NOT NULL,
        answer jsonb,
        evidence_ids uuid[] NOT NULL DEFAULT '{{}}',
        method text NOT NULL CHECK (method IN ('cql', 'llm', 'human')),
        confidence real,
        status text NOT NULL CHECK (status IN ('proposed', 'verified', 'blocked', 'edited', 'unanswered')),
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (case_id, link_id)
    );

    CREATE TABLE critiques (
        id bigserial PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        round int NOT NULL,
        criterion text NOT NULL,
        status text NOT NULL CHECK (status IN ('met', 'not_met', 'unclear')),
        chunk_ids uuid[] NOT NULL DEFAULT '{{}}',
        gap text,
        created_at timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE pas_bundles (
        id uuid PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        version int NOT NULL,
        idempotency_key text NOT NULL UNIQUE,
        bundle_json jsonb NOT NULL,
        bundle_hash text NOT NULL,
        validation_report jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (case_id, version)
    );

    CREATE TABLE approvals (
        id uuid PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        bundle_id uuid NOT NULL REFERENCES pas_bundles(id),
        bundle_hash text NOT NULL,
        approver_sub text NOT NULL,
        approver_role text NOT NULL CHECK (approver_role IN ('clinician', 'pa_coordinator')),
        attestation_text text NOT NULL,
        decision text NOT NULL CHECK (decision IN ('approve', 'request_changes', 'cancel')),
        comments text,
        created_at timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE submissions (
        id uuid PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        bundle_id uuid NOT NULL REFERENCES pas_bundles(id),
        idempotency_key text NOT NULL,
        attempt int NOT NULL,
        payer_claim_id text,
        http_status int,
        response_json jsonb,
        review_action text CHECK (review_action IN ('A1', 'A3', 'A4')),
        auth_number text,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (idempotency_key, attempt)
    );

    -- ---------- infrastructure ----------
    CREATE TABLE outbox (
        id bigserial PRIMARY KEY,
        topic text NOT NULL,
        dedupe_key text UNIQUE,                  -- e.g. ehr:DeviceRequest/123/_history/2
        payload jsonb NOT NULL,
        available_at timestamptz NOT NULL DEFAULT now(),
        attempts int NOT NULL DEFAULT 0,
        locked_by text,
        locked_until timestamptz,
        done_at timestamptz,
        last_error text,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX outbox_ready_idx ON outbox (available_at, id) WHERE done_at IS NULL;

    CREATE TABLE dead_letters (
        id bigserial PRIMARY KEY,
        outbox_id bigint NOT NULL,
        topic text NOT NULL,
        payload jsonb NOT NULL,
        error text NOT NULL,
        attempts int NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE policy_chunks (
        id uuid PRIMARY KEY,
        source text NOT NULL,
        doc_id text NOT NULL,
        version text NOT NULL,
        section text NOT NULL,
        text text NOT NULL,
        embedding vector(384),
        retrieved_at timestamptz NOT NULL,
        UNIQUE (doc_id, version, section)
    );

    CREATE TABLE llm_calls (
        id uuid PRIMARY KEY,
        case_id uuid REFERENCES cases(id),
        role text NOT NULL,
        model_alias text NOT NULL,
        model_id text NOT NULL,
        prompt_version text NOT NULL,
        input_hash text NOT NULL,
        output_hash text,
        tokens_in int,
        tokens_out int,
        latency_ms int,
        cost_usd numeric(12, 6),
        cache_hit boolean NOT NULL DEFAULT false,
        error text,
        created_at timestamptz NOT NULL DEFAULT now()
    );

    -- ---------- governance ----------
    CREATE TABLE audit_log (
        seq bigserial PRIMARY KEY,               -- insertion order
        ts timestamptz NOT NULL,
        actor text NOT NULL,
        action text NOT NULL,
        case_id uuid,
        resource text,
        decision text,
        policy_ids text[] NOT NULL DEFAULT '{{}}',
        input_hash text,
        output_hash text,
        details jsonb NOT NULL DEFAULT '{{}}',
        content_hash text NOT NULL,              -- sha256 of the fields above, set at insert
        -- set once by the sealer (chain order = sealing order, which only ever sees committed rows)
        chain_pos bigint UNIQUE,
        prev_hash text,
        row_hash text UNIQUE,
        sealed_at timestamptz,
        CHECK ((chain_pos IS NULL) = (row_hash IS NULL) AND (row_hash IS NULL) = (prev_hash IS NULL))
    );
    CREATE INDEX audit_case_idx ON audit_log (case_id, seq);
    CREATE INDEX audit_unsealed_idx ON audit_log (seq) WHERE row_hash IS NULL;

    -- Append-only, even for the table owner. The single permitted UPDATE is the sealer filling the
    -- chain columns of a not-yet-sealed row; every content column must stay byte-identical.
    CREATE FUNCTION audit_log_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'UPDATE'
           AND OLD.row_hash IS NULL AND NEW.row_hash IS NOT NULL
           AND (OLD.seq, OLD.ts, OLD.actor, OLD.action, OLD.case_id, OLD.resource, OLD.decision,
                OLD.policy_ids, OLD.input_hash, OLD.output_hash, OLD.details, OLD.content_hash)
               IS NOT DISTINCT FROM
               (NEW.seq, NEW.ts, NEW.actor, NEW.action, NEW.case_id, NEW.resource, NEW.decision,
                NEW.policy_ids, NEW.input_hash, NEW.output_hash, NEW.details, NEW.content_hash)
        THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'audit_log is append-only (% blocked)', TG_OP;
    END $$;
    CREATE TRIGGER audit_log_guard_row BEFORE UPDATE OR DELETE ON audit_log
        FOR EACH ROW EXECUTE FUNCTION audit_log_guard();
    CREATE TRIGGER audit_log_guard_truncate BEFORE TRUNCATE ON audit_log
        FOR EACH STATEMENT EXECUTE FUNCTION audit_log_guard();

    CREATE TABLE settings_flags (
        key text PRIMARY KEY,
        value text NOT NULL,
        updated_by text NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now()
    );
    INSERT INTO settings_flags (key, value, updated_by) VALUES ('autonomy_mode', 'normal', 'migration:0001');
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE IF EXISTS settings_flags, audit_log, llm_calls, policy_chunks, dead_letters, outbox,
        submissions, approvals, pas_bundles, critiques, answers, evidence, dtr_packages, crd_results,
        case_events, cases CASCADE;
    DROP FUNCTION IF EXISTS audit_log_guard();
    """)
