"""Phase 3: Reconciliation review versioning and append-only review audit logs.

Revision ID: 20261223_0009
Revises: 20261223_0008
Create Date: 2026-12-23

Strictly additive migration:
- Adds reconciliation_results.version for optimistic concurrency (HTTP 409).
- Creates append-only reconciliation_review_logs protected by BEFORE UPDATE OR
  DELETE database trigger (mirrors parcel_audit_logs in Stage 3).
- Does NOT modify any Stage B-F, Phase 1, or Phase 2 data.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "20261223_0009"
down_revision: Union[str, None] = "20261223_0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE reconciliation_results
            ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_results_queue
        ON reconciliation_results (part_id, is_test_data, review_status, feature_category, discrepancy_type);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS reconciliation_review_logs (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            result_id UUID NOT NULL REFERENCES reconciliation_results(id) ON DELETE RESTRICT,
            reconciliation_run_id UUID NOT NULL,
            part_id TEXT NOT NULL,
            previous_status VARCHAR(32) NOT NULL,
            new_status VARCHAR(32) NOT NULL,
            result_version INTEGER NOT NULL,
            reviewer_id TEXT NOT NULL,
            comment TEXT,
            idempotency_key VARCHAR(128),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

            CONSTRAINT ck_reconcile_review_logs_prev_status CHECK (
                previous_status IN ('pending', 'accepted', 'rejected', 'needs_more_evidence')
            ),
            CONSTRAINT ck_reconcile_review_logs_new_status CHECK (
                new_status IN ('accepted', 'rejected', 'needs_more_evidence')
            )
        );
        """
    )

    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_reconcile_review_logs_idempotency
        ON reconciliation_review_logs (result_id, idempotency_key)
        WHERE idempotency_key IS NOT NULL;
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_review_logs_result
        ON reconciliation_review_logs (result_id, created_at DESC);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_review_logs_part
        ON reconciliation_review_logs (part_id, created_at DESC);
        """
    )

    # Enforce strict append-only immutability at the database layer
    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_reconcile_review_log_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'reconciliation_review_logs is append-only; % is not permitted.', TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_reconcile_review_logs_append_only ON reconciliation_review_logs;
        CREATE TRIGGER trg_reconcile_review_logs_append_only
        BEFORE UPDATE OR DELETE ON reconciliation_review_logs
        FOR EACH ROW
        EXECUTE FUNCTION prevent_reconcile_review_log_mutation();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_reconcile_review_logs_append_only ON reconciliation_review_logs;")
    op.execute("DROP FUNCTION IF EXISTS prevent_reconcile_review_log_mutation();")
    op.execute("DROP INDEX IF EXISTS idx_reconcile_review_logs_part;")
    op.execute("DROP INDEX IF EXISTS idx_reconcile_review_logs_result;")
    op.execute("DROP INDEX IF EXISTS uq_reconcile_review_logs_idempotency;")
    op.execute("DROP TABLE IF EXISTS reconciliation_review_logs;")
    op.execute("DROP INDEX IF EXISTS idx_reconcile_results_queue;")
    op.execute("ALTER TABLE reconciliation_results DROP COLUMN IF EXISTS version;")
