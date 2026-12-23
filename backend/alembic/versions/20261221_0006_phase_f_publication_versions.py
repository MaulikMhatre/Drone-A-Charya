"""Phase F: versioned PMTiles publication tables and immutable snapshots.

Revision ID: 20261221_0006
Revises: 20261221_0005
Create Date: 2026-12-21
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261221_0006"
down_revision: Union[str, None] = "20261221_0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS publication_versions (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            part_id TEXT NOT NULL,
            version_number INTEGER NOT NULL CHECK (version_number >= 1),
            status VARCHAR(32) NOT NULL DEFAULT 'processing',
            is_current BOOLEAN NOT NULL DEFAULT FALSE,
            previous_publication_id UUID REFERENCES publication_versions(id) ON DELETE SET NULL,
            rollback_of_publication_id UUID REFERENCES publication_versions(id) ON DELETE SET NULL,
            source_snapshot_hash VARCHAR(64),
            feature_count INTEGER NOT NULL DEFAULT 0,
            feature_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
            tile_count INTEGER NOT NULL DEFAULT 0,
            min_zoom INTEGER NOT NULL DEFAULT 12,
            max_zoom INTEGER NOT NULL DEFAULT 20,
            bounds_wgs84 JSONB,
            archive_bucket VARCHAR(128),
            archive_object_key VARCHAR(1024),
            archive_size_bytes BIGINT,
            archive_sha256 VARCHAR(64),
            archive_verified BOOLEAN NOT NULL DEFAULT FALSE,
            packager_engine VARCHAR(64),
            blocking_flag_count INTEGER NOT NULL DEFAULT 0,
            include_public_flags BOOLEAN NOT NULL DEFAULT FALSE,
            public_flag_count INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            error_message TEXT,
            created_by TEXT NOT NULL,
            approved_by TEXT,
            approved_at TIMESTAMPTZ,
            published_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_publication_versions_part_version UNIQUE (part_id, version_number),
            CONSTRAINT ck_publication_versions_status CHECK (
                status IN (
                    'processing', 'validating', 'approved', 'publishing',
                    'published', 'failed', 'superseded', 'rolled_back'
                )
            ),
            CONSTRAINT ck_publication_versions_zoom CHECK (
                min_zoom >= 0 AND max_zoom <= 24 AND min_zoom <= max_zoom
            )
        );
        """
    )

    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_publication_versions_one_current
        ON publication_versions (part_id)
        WHERE is_current = TRUE;
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_publication_versions_part_status
        ON publication_versions (part_id, status, version_number DESC);
        """
    )

    # Immutable frozen non-PII snapshot of eligible features for one publication version.
    # Guarantees unpublished concurrent edits never leak into an in-progress PMTiles archive.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS publication_snapshot_features (
            publication_id UUID NOT NULL REFERENCES publication_versions(id) ON DELETE CASCADE,
            feature_id UUID NOT NULL,
            feature_type TEXT NOT NULL,
            stage TEXT NOT NULL,
            feature_version INTEGER NOT NULL,
            area_sqm NUMERIC(12, 2),
            confidence_score NUMERIC(4, 3),
            routing_tier TEXT,
            has_overlap BOOLEAN NOT NULL DEFAULT FALSE,
            geom geometry(MultiPolygon, 4326) NOT NULL,
            PRIMARY KEY (publication_id, feature_id)
        );
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_pub_snapshot_features_geom
        ON publication_snapshot_features USING GIST (geom);
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_pub_snapshot_features_geom;")
    op.execute("DROP TABLE IF EXISTS publication_snapshot_features;")
    op.execute("DROP INDEX IF EXISTS idx_publication_versions_part_status;")
    op.execute("DROP INDEX IF EXISTS uq_publication_versions_one_current;")
    op.execute("DROP TABLE IF EXISTS publication_versions;")
