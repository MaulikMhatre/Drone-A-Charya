"""Phase 3 stabilization: non-destructive cadastral feature lifecycle.

Revision ID: 20261223_0010
Revises: 20261223_0009
Create Date: 2026-12-23

Strictly additive migration:
- Adds cadastral_features.is_superseded (DEFAULT FALSE) and
  cadastral_features.superseded_by_run_id (FK processing_runs.id ON DELETE SET NULL)
  so re-running Stage 2 AI inference NEVER deletes features referenced by
  topology_flags (ON DELETE CASCADE), reconciliation_result_features
  (ON DELETE SET NULL), parcel_audit_logs, or publication snapshots.
- Adds partial index idx_cadastral_features_part_active for active feature queries.
- Updates mvt_cadastral_features to exclude superseded AI features from live tiles.
- Preserves 100% of existing rows and history.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "20261223_0010"
down_revision: Union[str, None] = "20261223_0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE cadastral_features
            ADD COLUMN IF NOT EXISTS is_superseded BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS superseded_by_run_id UUID NULL
                REFERENCES processing_runs(id) ON DELETE SET NULL;
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_cadastral_features_part_active
        ON cadastral_features (part_id, feature_type)
        WHERE is_superseded = FALSE;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.mvt_cadastral_features(z integer, x integer, y integer, query_params json)
        RETURNS bytea
        LANGUAGE plpgsql
        STABLE PARALLEL SAFE
        AS $function$
        DECLARE
            mvt bytea;
            target_part_id text := query_params->>'part_id';
            bbox_3857 geometry := ST_TileEnvelope(z, x, y);
            bbox_4326 geometry := ST_Transform(bbox_3857, 4326);
        BEGIN
            SELECT INTO mvt ST_AsMVT(tile, 'mvt_cadastral_features', 4096, 'geom')
            FROM (
                SELECT
                    id::text AS id,
                    part_id,
                    feature_type,
                    stage,
                    version,
                    COALESCE(area_sqm, 0)::float8 AS area_sqm,
                    COALESCE(confidence_score, 0)::float8 AS confidence_score,
                    routing_tier,
                    has_overlap,
                    is_locked,
                    ST_AsMVTGeom(
                        ST_Transform(geom, 3857),
                        bbox_3857,
                        4096,
                        64,
                        true
                    ) AS geom
                FROM cadastral_features
                WHERE
                    is_superseded = FALSE
                    AND (target_part_id IS NULL OR target_part_id = '' OR part_id = target_part_id)
                    AND geom && bbox_4326
                    AND ST_Intersects(geom, bbox_4326)
            ) AS tile
            WHERE geom IS NOT NULL;

            RETURN COALESCE(mvt, ''::bytea);
        END;
        $function$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.mvt_cadastral_features(z integer, x integer, y integer, query_params json)
        RETURNS bytea
        LANGUAGE plpgsql
        STABLE PARALLEL SAFE
        AS $function$
        DECLARE
            mvt bytea;
            target_part_id text := query_params->>'part_id';
            bbox_3857 geometry := ST_TileEnvelope(z, x, y);
            bbox_4326 geometry := ST_Transform(bbox_3857, 4326);
        BEGIN
            SELECT INTO mvt ST_AsMVT(tile, 'mvt_cadastral_features', 4096, 'geom')
            FROM (
                SELECT
                    id::text AS id,
                    part_id,
                    feature_type,
                    stage,
                    version,
                    COALESCE(area_sqm, 0)::float8 AS area_sqm,
                    COALESCE(confidence_score, 0)::float8 AS confidence_score,
                    routing_tier,
                    has_overlap,
                    is_locked,
                    ST_AsMVTGeom(
                        ST_Transform(geom, 3857),
                        bbox_3857,
                        4096,
                        64,
                        true
                    ) AS geom
                FROM cadastral_features
                WHERE
                    (target_part_id IS NULL OR target_part_id = '' OR part_id = target_part_id)
                    AND geom && bbox_4326
                    AND ST_Intersects(geom, bbox_4326)
            ) AS tile
            WHERE geom IS NOT NULL;

            RETURN COALESCE(mvt, ''::bytea);
        END;
        $function$;
        """
    )
    op.execute("DROP INDEX IF EXISTS idx_cadastral_features_part_active;")
    op.execute(
        """
        ALTER TABLE cadastral_features
            DROP COLUMN IF EXISTS superseded_by_run_id,
            DROP COLUMN IF EXISTS is_superseded;
        """
    )
