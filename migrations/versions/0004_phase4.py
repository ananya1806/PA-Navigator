"""Phase 4: reviewer acknowledgements, SLA state, autonomy values.

Revision ID: 0004
Revises: 0003
"""
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.execute("""
    -- Per-item acknowledgements: approval needs one for every flagged item on that exact bundle.
    CREATE TABLE answer_acks (
        id bigserial PRIMARY KEY,
        case_id uuid NOT NULL REFERENCES cases(id),
        bundle_id uuid NOT NULL REFERENCES pas_bundles(id),
        item text NOT NULL,                     -- item:<linkId> | criterion:<id>
        user_sub text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (bundle_id, item, user_sub)
    );

    -- SLA timers on submitted/pended cases: at_risk at 75% of the payer's window, breached at 100%.
    ALTER TABLE cases ADD COLUMN sla_state text CHECK (sla_state IN ('at_risk', 'breached'));
    CREATE INDEX cases_sla_idx ON cases (decision_due_at) WHERE decision_due_at IS NOT NULL;

    ALTER TABLE settings_flags ADD CONSTRAINT settings_flags_autonomy_check
        CHECK (key <> 'autonomy_mode' OR value IN ('normal', 'assist_only', 'off'));
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE settings_flags DROP CONSTRAINT IF EXISTS settings_flags_autonomy_check;
    DROP INDEX IF EXISTS cases_sla_idx;
    ALTER TABLE cases DROP COLUMN IF EXISTS sla_state;
    DROP TABLE IF EXISTS answer_acks;
    """)
