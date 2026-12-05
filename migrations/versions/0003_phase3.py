"""Phase 3: LLM call log with replayable payloads, keyword search over policy chunks, X12 codes.

Revision ID: 0003
Revises: 0002
"""
from alembic import op

revision = "0003"
down_revision = "0002"

X12 = "('A1', 'A2', 'A3', 'A4', 'A6', 'CT', 'NA')"


def upgrade() -> None:
    op.execute(f"""
    -- Review actions are stored as their standard X12 meaning (payer profiles translate deviations).
    ALTER TABLE submissions DROP CONSTRAINT IF EXISTS submissions_review_action_check;
    ALTER TABLE submissions ADD CONSTRAINT submissions_review_action_check CHECK (review_action IN {X12});
    ALTER TABLE inquiries DROP CONSTRAINT IF EXISTS inquiries_review_action_check;
    ALTER TABLE inquiries ADD CONSTRAINT inquiries_review_action_check CHECK (review_action IN {X12});

    -- Every LLM call: what was sent (pseudonymised only), what came back, cost, and whether it was a
    -- cache hit. Rows are what the eval runner replays, and what a reviewer audits.
    ALTER TABLE llm_calls
        ADD COLUMN request_json jsonb,
        ADD COLUMN response_text text,
        ADD COLUMN parsed_json jsonb,
        ADD COLUMN status text NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'invalid', 'error'));
    CREATE INDEX llm_calls_replay_idx ON llm_calls (role, prompt_version, input_hash, created_at DESC)
        WHERE status = 'ok';
    CREATE INDEX llm_calls_case_idx ON llm_calls (case_id, created_at);

    -- Policy retrieval works with or without an embedding provider: keyword search is always there.
    ALTER TABLE policy_chunks DROP COLUMN embedding;
    ALTER TABLE policy_chunks
        ADD COLUMN embedding vector(768),
        ADD COLUMN ord int NOT NULL DEFAULT 0,
        ADD COLUMN tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', section || ' ' || text)) STORED;
    CREATE INDEX policy_chunks_tsv_idx ON policy_chunks USING gin (tsv);

    -- One row per document the Quarantined Extractor has read for a case (idempotency + the reviewer's
    -- injection banner). Facts themselves are evidence rows (kind text_span).
    CREATE TABLE extractions (
        id bigserial PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        source_ref text NOT NULL,
        source_hash text NOT NULL,
        llm_call_id uuid REFERENCES llm_calls(id),
        accepted int NOT NULL,
        rejected int NOT NULL,
        rejections jsonb NOT NULL DEFAULT '[]',
        injection_score real NOT NULL DEFAULT 0,
        injection_signals text[] NOT NULL DEFAULT '{{}}',
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (case_id, source_ref, source_hash)
    );

    -- Who produced a criterion assessment: the deterministic rules or the LLM critic.
    ALTER TABLE critiques ADD COLUMN source text NOT NULL DEFAULT 'llm' CHECK (source IN ('rules', 'llm'));
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE critiques DROP COLUMN IF EXISTS source;
    DROP TABLE IF EXISTS extractions;
    DROP INDEX IF EXISTS policy_chunks_tsv_idx;
    ALTER TABLE policy_chunks DROP COLUMN IF EXISTS tsv, DROP COLUMN IF EXISTS ord, DROP COLUMN IF EXISTS embedding;
    ALTER TABLE policy_chunks ADD COLUMN embedding vector(384);
    DROP INDEX IF EXISTS llm_calls_case_idx, llm_calls_replay_idx;
    ALTER TABLE llm_calls DROP COLUMN IF EXISTS status, DROP COLUMN IF EXISTS parsed_json,
        DROP COLUMN IF EXISTS response_text, DROP COLUMN IF EXISTS request_json;
    DELETE FROM inquiries WHERE review_action NOT IN ('A1', 'A3', 'A4');
    DELETE FROM submissions WHERE review_action NOT IN ('A1', 'A3', 'A4');
    ALTER TABLE inquiries DROP CONSTRAINT IF EXISTS inquiries_review_action_check;
    ALTER TABLE inquiries ADD CONSTRAINT inquiries_review_action_check CHECK (review_action IN ('A1', 'A3', 'A4'));
    ALTER TABLE submissions DROP CONSTRAINT IF EXISTS submissions_review_action_check;
    ALTER TABLE submissions ADD CONSTRAINT submissions_review_action_check
        CHECK (review_action IN ('A1', 'A3', 'A4'));
    """)
