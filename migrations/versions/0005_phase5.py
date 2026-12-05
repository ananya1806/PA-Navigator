"""Phase 5: appeal letter drafts (propose-only).

Revision ID: 0005
Revises: 0004
"""
from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.execute("""
    -- A drafted reconsideration letter for a denied request, for a person to review and send. Stored
    -- pseudonymised, exactly as validated, with the evidence and policy items its markers resolve to.
    CREATE TABLE appeal_drafts (
        id uuid PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        llm_call_id uuid REFERENCES llm_calls(id),
        draft_json jsonb NOT NULL,
        items_json jsonb NOT NULL,              -- {"E1": "...", "P1": {"section": ..., "text": ...}}
        status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'discarded')),
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX appeal_drafts_case_idx ON appeal_drafts (case_id, created_at);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS appeal_drafts;")
