"""Stage 2 ONNX inference hardening: processing_runs provenance and checkpoints.

Revision ID: 20261221_0003
Revises: 20261221_0002
Create Date: 2026-12-21

Additive, non-destructive migration creating processing_runs and linking
cadastral_features.processing_run_id for full ML provenance tracking.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261221_0003"
down_revision: Union[str, None] = "20261221_0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS processing_runs (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            job_id UUID NOT NULL REFERENCES processing_jobs(id) ON DELETE CASCADE,
            part_id TEXT NOT NULL,
            run_type VARCHAR(32) NOT NULL DEFAULT 'onnx_inference',
            status VARCHAR(32) NOT NULL DEFAULT 'running',
            model_filename VARCHAR(255),
            model_sha256 VARCHAR(64),
            execution_providers JSONB NOT NULL DEFAULT '[]'::jsonb,
            preprocessing_config JSONB NOT NULL DEFAULT '{}'::jsonb,
            ortho_cog_key TEXT,
            dsm_cog_key TEXT,
            tile_size INTEGER NOT NULL DEFAULT 512,
            tile_stride INTEGER NOT NULL DEFAULT 384,
            tiles_total INTEGER NOT NULL DEFAULT 0,
            tiles_completed INTEGER NOT NULL DEFAULT 0,
            tiles_skipped INTEGER NOT NULL DEFAULT 0,
            tiles_failed INTEGER NOT NULL DEFAULT 0,
            checkpoint_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            feature_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
            error_message TEXT,
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT ck_processing_runs_status
                CHECK (status IN ('running', 'completed', 'failed', 'superseded')),
            CONSTRAINT ck_processing_runs_run_type
                CHECK (run_type IN ('onnx_inference'))
        );
        """
    )

    op.execute("CREATE INDEX IF NOT EXISTS idx_processing_runs_job_id ON processing_runs (job_id);")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_processing_runs_part_status ON processing_runs (part_id, status);"
    )

    op.execute(
        """
        ALTER TABLE cadastral_features
            ADD COLUMN IF NOT EXISTS processing_run_id UUID;
        """
    )

    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'fk_cadastral_features_processing_run_id'
            ) THEN
                ALTER TABLE cadastral_features
                    ADD CONSTRAINT fk_cadastral_features_processing_run_id
                    FOREIGN KEY (processing_run_id) REFERENCES processing_runs(id) ON DELETE SET NULL;
            END IF;
        END $$;
        """
    )

    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_cadastral_features_processing_run_id "
        "ON cadastral_features (processing_run_id);"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_cadastral_features_processing_run_id;")
    op.execute(
        "ALTER TABLE cadastral_features DROP CONSTRAINT IF EXISTS fk_cadastral_features_processing_run_id;"
    )
    op.execute("ALTER TABLE cadastral_features DROP COLUMN IF EXISTS processing_run_id;")

    op.execute("DROP INDEX IF EXISTS idx_processing_runs_part_status;")
    op.execute("DROP INDEX IF EXISTS idx_processing_runs_job_id;")
    op.execute("DROP TABLE IF EXISTS processing_runs;")
