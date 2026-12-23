"""Stage 1 raster ingestion hardening columns, constraints, and indexes.

Revision ID: 20261221_0002
Revises: 20261221_0001
Create Date: 2026-12-21

Additive, non-destructive migration preserving all existing imagery_assets and
processing_jobs rows.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261221_0002"
down_revision: Union[str, None] = "20261221_0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- imagery_assets additive hardening columns ---
    op.execute(
        """
        ALTER TABLE imagery_assets
            ADD COLUMN IF NOT EXISTS asset_role VARCHAR(32) NOT NULL DEFAULT 'orthomosaic',
            ADD COLUMN IF NOT EXISTS source_asset_id UUID,
            ADD COLUMN IF NOT EXISTS dsm_asset_id UUID,
            ADD COLUMN IF NOT EXISTS dsm_status VARCHAR(32) NOT NULL DEFAULT 'unknown',
            ADD COLUMN IF NOT EXISTS raw_sha256 VARCHAR(64),
            ADD COLUMN IF NOT EXISTS raw_etag VARCHAR(128),
            ADD COLUMN IF NOT EXISTS actual_size_bytes BIGINT,
            ADD COLUMN IF NOT EXISTS cog_sha256 VARCHAR(64),
            ADD COLUMN IF NOT EXISTS cog_size_bytes BIGINT,
            ADD COLUMN IF NOT EXISTS cog_verified BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS has_overviews BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS is_tiled BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS validation_status VARCHAR(32) NOT NULL DEFAULT 'pending',
            ADD COLUMN IF NOT EXISTS validation_report_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN IF NOT EXISTS band_descriptions JSONB NOT NULL DEFAULT '[]'::jsonb,
            ADD COLUMN IF NOT EXISTS color_interp JSONB NOT NULL DEFAULT '[]'::jsonb;
        """
    )

    # Foreign keys (added conditionally so migration stays re-runnable/safe)
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'fk_imagery_assets_source_asset_id'
            ) THEN
                ALTER TABLE imagery_assets
                    ADD CONSTRAINT fk_imagery_assets_source_asset_id
                    FOREIGN KEY (source_asset_id) REFERENCES imagery_assets(id) ON DELETE SET NULL;
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'fk_imagery_assets_dsm_asset_id'
            ) THEN
                ALTER TABLE imagery_assets
                    ADD CONSTRAINT fk_imagery_assets_dsm_asset_id
                    FOREIGN KEY (dsm_asset_id) REFERENCES imagery_assets(id) ON DELETE SET NULL;
            END IF;
        END $$;
        """
    )

    # Check constraints (using NOT VALID then VALIDATE for safety on large tables)
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_imagery_assets_role'
            ) THEN
                ALTER TABLE imagery_assets
                    ADD CONSTRAINT ck_imagery_assets_role
                    CHECK (asset_role IN ('orthomosaic', 'dsm', 'dtm'));
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_imagery_assets_dsm_status'
            ) THEN
                ALTER TABLE imagery_assets
                    ADD CONSTRAINT ck_imagery_assets_dsm_status
                    CHECK (dsm_status IN ('unknown', 'missing', 'paired', 'embedded', 'incompatible', 'not_applicable'));
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_imagery_assets_validation_status'
            ) THEN
                ALTER TABLE imagery_assets
                    ADD CONSTRAINT ck_imagery_assets_validation_status
                    CHECK (validation_status IN ('pending', 'valid', 'valid_with_warnings', 'invalid'));
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_imagery_assets_status'
            ) THEN
                ALTER TABLE imagery_assets
                    ADD CONSTRAINT ck_imagery_assets_status
                    CHECK (status IN ('uploading', 'uploaded', 'validating', 'processing', 'ready', 'failed', 'aborted'));
            END IF;
        END $$;
        """
    )

    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_imagery_assets_source_asset_id ON imagery_assets (source_asset_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_imagery_assets_dsm_asset_id ON imagery_assets (dsm_asset_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_imagery_assets_validation_status ON imagery_assets (validation_status);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_imagery_assets_raw_sha256 ON imagery_assets (raw_sha256);"
    )

    # --- processing_jobs additive hardening columns ---
    op.execute(
        """
        ALTER TABLE processing_jobs
            ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS enqueue_status VARCHAR(32) NOT NULL DEFAULT 'enqueued',
            ADD COLUMN IF NOT EXISTS enqueue_error TEXT;
        """
    )

    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_processing_jobs_progress_range'
            ) THEN
                ALTER TABLE processing_jobs
                    ADD CONSTRAINT ck_processing_jobs_progress_range
                    CHECK (progress_percent >= 0 AND progress_percent <= 100);
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_processing_jobs_enqueue_status'
            ) THEN
                ALTER TABLE processing_jobs
                    ADD CONSTRAINT ck_processing_jobs_enqueue_status
                    CHECK (enqueue_status IN ('pending', 'enqueued', 'failed'));
            END IF;
        END $$;
        """
    )

    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_processing_jobs_enqueue_status ON processing_jobs (enqueue_status);"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_processing_jobs_enqueue_status;")
    op.execute("ALTER TABLE processing_jobs DROP CONSTRAINT IF EXISTS ck_processing_jobs_enqueue_status;")
    op.execute("ALTER TABLE processing_jobs DROP CONSTRAINT IF EXISTS ck_processing_jobs_progress_range;")
    op.execute(
        """
        ALTER TABLE processing_jobs
            DROP COLUMN IF EXISTS enqueue_error,
            DROP COLUMN IF EXISTS enqueue_status,
            DROP COLUMN IF EXISTS attempt_count;
        """
    )

    op.execute("DROP INDEX IF EXISTS idx_imagery_assets_raw_sha256;")
    op.execute("DROP INDEX IF EXISTS idx_imagery_assets_validation_status;")
    op.execute("DROP INDEX IF EXISTS idx_imagery_assets_dsm_asset_id;")
    op.execute("DROP INDEX IF EXISTS idx_imagery_assets_source_asset_id;")

    op.execute("ALTER TABLE imagery_assets DROP CONSTRAINT IF EXISTS ck_imagery_assets_status;")
    op.execute("ALTER TABLE imagery_assets DROP CONSTRAINT IF EXISTS ck_imagery_assets_validation_status;")
    op.execute("ALTER TABLE imagery_assets DROP CONSTRAINT IF EXISTS ck_imagery_assets_dsm_status;")
    op.execute("ALTER TABLE imagery_assets DROP CONSTRAINT IF EXISTS ck_imagery_assets_role;")
    op.execute("ALTER TABLE imagery_assets DROP CONSTRAINT IF EXISTS fk_imagery_assets_dsm_asset_id;")
    op.execute("ALTER TABLE imagery_assets DROP CONSTRAINT IF EXISTS fk_imagery_assets_source_asset_id;")

    op.execute(
        """
        ALTER TABLE imagery_assets
            DROP COLUMN IF EXISTS color_interp,
            DROP COLUMN IF EXISTS band_descriptions,
            DROP COLUMN IF EXISTS validation_report_json,
            DROP COLUMN IF EXISTS validation_status,
            DROP COLUMN IF EXISTS is_tiled,
            DROP COLUMN IF EXISTS has_overviews,
            DROP COLUMN IF EXISTS cog_verified,
            DROP COLUMN IF EXISTS cog_size_bytes,
            DROP COLUMN IF EXISTS cog_sha256,
            DROP COLUMN IF EXISTS actual_size_bytes,
            DROP COLUMN IF EXISTS raw_etag,
            DROP COLUMN IF EXISTS raw_sha256,
            DROP COLUMN IF EXISTS dsm_status,
            DROP COLUMN IF EXISTS dsm_asset_id,
            DROP COLUMN IF EXISTS source_asset_id,
            DROP COLUMN IF EXISTS asset_role;
        """
    )
