"""Phase 2: payer inquiries, code-validation cache, outbox topic index.

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.execute("""
    -- $inquire results while a case is PENDED (submissions holds $submit attempts only)
    CREATE TABLE inquiries (
        id bigserial PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        submission_id uuid NOT NULL REFERENCES submissions(id),
        http_status int,
        claim_response_id text,
        review_action text CHECK (review_action IN ('A1', 'A3', 'A4')),
        auth_number text,
        matched boolean NOT NULL,              -- echoed item trace number == our idempotency key
        response_json jsonb,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX inquiries_case_idx ON inquiries (case_id, id);

    -- ICD-10-CM / HCPCS validity, cached from NLM Clinical Tables (codes only, never patient data)
    CREATE TABLE code_cache (
        system text NOT NULL,
        code text NOT NULL,
        valid boolean NOT NULL,
        display text,
        checked_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (system, code)
    );

    CREATE INDEX outbox_topic_ready_idx ON outbox (topic, available_at, id) WHERE done_at IS NULL;
    CREATE INDEX submissions_case_idx ON submissions (case_id, attempt);
    CREATE INDEX approvals_case_idx ON approvals (case_id, created_at);
    """)


def downgrade() -> None:
    op.execute("""
    DROP INDEX IF EXISTS approvals_case_idx, submissions_case_idx, outbox_topic_ready_idx;
    DROP TABLE IF EXISTS code_cache, inquiries;
    """)
