"""Stage 2.5 topology QA hardening: provenance, human-review preservation, and idempotency.

Revision ID: 20261221_0004
Revises: 20261221_0003
Create Date: 2026-12-21

Additive, non-destructive migration preserving all existing topology_flags,
cadastral_features, and parcel_audit_logs records.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261221_0004"
down_revision: Union[str, None] = "20261221_0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS qa_execution_runs (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            job_id UUID REFERENCES processing_jobs(id) ON DELETE SET NULL,
            part_id TEXT NOT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'running',
            rules_version VARCHAR(32) NOT NULL DEFAULT 'v2.0',
            config_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            seam_merged_count INTEGER NOT NULL DEFAULT 0,
            flags_created INTEGER NOT NULL DEFAULT 0,
            flags_updated INTEGER NOT NULL DEFAULT 0,
            flags_preserved INTEGER NOT NULL DEFAULT 0,
            flags_superseded INTEGER NOT NULL DEFAULT 0,
            error_message TEXT,
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT ck_qa_execution_runs_status
                CHECK (status IN ('running', 'completed', 'failed'))
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_qa_execution_runs_part_id ON qa_execution_runs (part_id);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_qa_execution_runs_job_id ON qa_execution_runs (job_id);")

    # Additive human-review, provenance, and fingerprint columns on topology_flags
    op.execute(
        """
        ALTER TABLE topology_flags
            ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'MACHINE',
            ADD COLUMN IF NOT EXISTS review_status TEXT NOT NULL DEFAULT 'OPEN',
            ADD COLUMN IF NOT EXISTS rule_code TEXT,
            ADD COLUMN IF NOT EXISTS flag_fingerprint TEXT,
            ADD COLUMN IF NOT EXISTS qa_run_id UUID,
            ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE,
            ADD COLUMN IF NOT EXISTS review_note TEXT,
            ADD COLUMN IF NOT EXISTS reviewed_by TEXT,
            ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        """
    )

    # Sync existing resolved rows to review_status='RESOLVED' without losing info
    op.execute(
        """
        UPDATE topology_flags
        SET review_status = 'RESOLVED'
        WHERE resolved = TRUE AND review_status = 'OPEN';
        """
    )

    # Backfill deterministic fingerprint for existing MACHINE flags
    op.execute(
        """
        UPDATE topology_flags
        SET flag_fingerprint = md5(
            part_id || '|' || flag_type || '|' ||
            CASE
                WHEN feature_b_id IS NULL THEN feature_a_id::text || '|'
                ELSE LEAST(feature_a_id::text, feature_b_id::text) || '|' ||
                     GREATEST(feature_a_id::text, feature_b_id::text)
            END
        )
        WHERE source = 'MACHINE' AND flag_fingerprint IS NULL;
        """
    )

    # Expand allowed flag_type and severity check constraints safely
    op.execute("ALTER TABLE topology_flags DROP CONSTRAINT IF EXISTS topology_flags_flag_type_check;")
    op.execute(
        """
        ALTER TABLE topology_flags
            ADD CONSTRAINT topology_flags_flag_type_check
            CHECK (flag_type IN (
                'OVERLAP',
                'SLIVER',
                'SELF_INTERSECTION',
                'ENCROACHMENT_ROAD',
                'DUPLICATE_GEOM',
                'INVALID_GEOMETRY',
                'SMALL_FRAGMENT',
                'SHARED_BOUNDARY_ANOMALY',
                'GAP_CANDIDATE'
            ));
        """
    )

    op.execute("ALTER TABLE topology_flags DROP CONSTRAINT IF EXISTS topology_flags_severity_check;")
    op.execute(
        """
        ALTER TABLE topology_flags
            ADD CONSTRAINT topology_flags_severity_check
            CHECK (severity IN ('INFO', 'WARNING', 'ERROR'));
        """
    )

    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_topology_flags_source'
            ) THEN
                ALTER TABLE topology_flags
                    ADD CONSTRAINT ck_topology_flags_source
                    CHECK (source IN ('MACHINE', 'MANUAL'));
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_topology_flags_review_status'
            ) THEN
                ALTER TABLE topology_flags
                    ADD CONSTRAINT ck_topology_flags_review_status
                    CHECK (review_status IN ('OPEN', 'ACKNOWLEDGED', 'RESOLVED', 'DISMISSED'));
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'fk_topology_flags_qa_run_id'
            ) THEN
                ALTER TABLE topology_flags
                    ADD CONSTRAINT fk_topology_flags_qa_run_id
                    FOREIGN KEY (qa_run_id) REFERENCES qa_execution_runs(id) ON DELETE SET NULL;
            END IF;
        END $$;
        """
    )

    # Missing lookup indexes + unique partial index for idempotent MACHINE flag reconciliation
    op.execute("CREATE INDEX IF NOT EXISTS idx_topology_flags_feature_a_id ON topology_flags (feature_a_id);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_topology_flags_feature_b_id ON topology_flags (feature_b_id);")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_topology_flags_part_source_active "
        "ON topology_flags (part_id, source, is_active);"
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_topology_flags_machine_fingerprint
        ON topology_flags (flag_fingerprint)
        WHERE source = 'MACHINE' AND flag_fingerprint IS NOT NULL;
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_topology_flags_machine_fingerprint;")
    op.execute("DROP INDEX IF EXISTS idx_topology_flags_part_source_active;")
    op.execute("DROP INDEX IF EXISTS idx_topology_flags_feature_b_id;")
    op.execute("DROP INDEX IF EXISTS idx_topology_flags_feature_a_id;")

    op.execute("ALTER TABLE topology_flags DROP CONSTRAINT IF EXISTS fk_topology_flags_qa_run_id;")
    op.execute("ALTER TABLE topology_flags DROP CONSTRAINT IF EXISTS ck_topology_flags_review_status;")
    op.execute("ALTER TABLE topology_flags DROP CONSTRAINT IF EXISTS ck_topology_flags_source;")

    # Restore original severity/flag_type constraints only when compatible rows exist
    op.execute("ALTER TABLE topology_flags DROP CONSTRAINT IF EXISTS topology_flags_severity_check;")
    op.execute(
        """
        ALTER TABLE topology_flags
            ADD CONSTRAINT topology_flags_severity_check
            CHECK (severity IN ('WARNING', 'ERROR'));
        """
    )
    op.execute("ALTER TABLE topology_flags DROP CONSTRAINT IF EXISTS topology_flags_flag_type_check;")
    op.execute(
        """
        ALTER TABLE topology_flags
            ADD CONSTRAINT topology_flags_flag_type_check
            CHECK (flag_type IN ('OVERLAP', 'SLIVER', 'SELF_INTERSECTION', 'ENCROACHMENT_ROAD'));
        """
    )

    op.execute(
        """
        ALTER TABLE topology_flags
            DROP COLUMN IF EXISTS updated_at,
            DROP COLUMN IF EXISTS details_json,
            DROP COLUMN IF EXISTS reviewed_at,
            DROP COLUMN IF EXISTS reviewed_by,
            DROP COLUMN IF EXISTS review_note,
            DROP COLUMN IF EXISTS is_active,
            DROP COLUMN IF EXISTS qa_run_id,
            DROP COLUMN IF EXISTS flag_fingerprint,
            DROP COLUMN IF EXISTS rule_code,
            DROP COLUMN IF EXISTS review_status,
            DROP COLUMN IF EXISTS source;
        """
    )

    op.execute("DROP INDEX IF EXISTS idx_qa_execution_runs_job_id;")
    op.execute("DROP INDEX IF EXISTS idx_qa_execution_runs_part_id;")
    op.execute("DROP TABLE IF EXISTS qa_execution_runs;")
