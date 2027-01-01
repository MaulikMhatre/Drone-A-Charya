"""Persistent spatial part-to-reference-AOI linkage table.

Revision ID: 20261230_0012
Revises: 20261223_0011
Create Date: 2026-12-30

Strictly additive migration:
- Creates `part_reference_links` to persist verified PostGIS spatial overlap
  between extracted UAV orthomosaic parts (UUID `part_id`) and reference data
  sources / legacy AOI identifiers (e.g. `neelbad_uav_aoi`).
- Never mutates existing `cadastral_features`, `reference_features`,
  `reconciliation_runs`, or `reconciliation_results` records.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "20261230_0012"
down_revision: Union[str, None] = "20261223_0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS part_reference_links (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            part_id TEXT NOT NULL,
            source_id UUID NOT NULL REFERENCES reference_sources(id) ON DELETE CASCADE,
            reference_aoi_part_id TEXT,
            intersecting_feature_count INTEGER NOT NULL DEFAULT 0,
            total_source_feature_count INTEGER NOT NULL DEFAULT 0,
            min_distance_m DOUBLE PRECISION,
            is_spatially_compatible BOOLEAN NOT NULL DEFAULT FALSE,
            match_method VARCHAR(48) NOT NULL DEFAULT 'postgis_st_intersects',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_part_reference_link UNIQUE (part_id, source_id),
            CONSTRAINT chk_part_ref_counts_nonneg CHECK (
                intersecting_feature_count >= 0 AND total_source_feature_count >= 0
            )
        );
        CREATE INDEX IF NOT EXISTS idx_part_ref_links_part_id ON part_reference_links (part_id);
        CREATE INDEX IF NOT EXISTS idx_part_ref_links_compatible ON part_reference_links (part_id, is_spatially_compatible);
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS part_reference_links;")
