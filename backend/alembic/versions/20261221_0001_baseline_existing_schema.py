"""Baseline schema matching existing Docker SQL init scripts.

Revision ID: 20261221_0001
Revises:
Create Date: 2026-12-21

Preserves backend/sql/{init,02_cadastral,03_topology_and_audit}.sql verbatim.
All DDL statements are idempotent (IF NOT EXISTS / CREATE OR REPLACE) so this
baseline safely adopts BOTH fresh empty databases and existing databases created
by docker-entrypoint-initdb.d without dropping or recreating any data.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261221_0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto;")

    # --- init.sql ---
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS imagery_assets (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            filename VARCHAR(512) NOT NULL,
            content_type VARCHAR(128) NOT NULL DEFAULT 'image/tiff',
            file_size_bytes BIGINT NOT NULL,
            raw_bucket VARCHAR(128) NOT NULL,
            raw_object_key VARCHAR(1024) NOT NULL,
            cog_bucket VARCHAR(128),
            cog_object_key VARCHAR(1024),
            upload_id VARCHAR(512),
            status VARCHAR(32) NOT NULL DEFAULT 'uploading',
            crs VARCHAR(128),
            width INTEGER,
            height INTEGER,
            band_count INTEGER,
            dtype VARCHAR(32),
            gsd_x DOUBLE PRECISION,
            gsd_y DOUBLE PRECISION,
            nodata DOUBLE PRECISION,
            footprint geometry(Polygon, 4326),
            metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            error_message TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_imagery_assets_status ON imagery_assets (status);")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_imagery_assets_created_at ON imagery_assets (created_at DESC);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_imagery_assets_footprint ON imagery_assets USING GIST (footprint);"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS processing_jobs (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            asset_id UUID NOT NULL REFERENCES imagery_assets(id) ON DELETE CASCADE,
            job_type VARCHAR(64) NOT NULL DEFAULT 'cog_conversion',
            celery_task_id VARCHAR(255),
            status VARCHAR(32) NOT NULL DEFAULT 'queued',
            progress_percent INTEGER NOT NULL DEFAULT 0,
            stage VARCHAR(128) NOT NULL DEFAULT 'queued',
            error_message TEXT,
            result_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            started_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_processing_jobs_asset_id ON processing_jobs (asset_id);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_processing_jobs_status ON processing_jobs (status);")

    # --- 02_cadastral.sql ---
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS cadastral_features (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            part_id TEXT NOT NULL,
            feature_type TEXT NOT NULL CHECK (feature_type IN ('PARCEL', 'BUILDING', 'ROAD', 'WATER')),
            stage TEXT NOT NULL DEFAULT 'MAP_1_AI',
            geom geometry(MultiPolygon, 4326) NOT NULL,
            owner_name TEXT NOT NULL DEFAULT 'Unassigned',
            confidence_score NUMERIC(4, 3) NOT NULL DEFAULT 0.000,
            routing_tier TEXT NOT NULL CHECK (routing_tier IN ('HIGH', 'MEDIUM', 'LOW')) DEFAULT 'LOW',
            has_overlap BOOLEAN NOT NULL DEFAULT FALSE,
            is_locked BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_cadastral_features_geom ON cadastral_features USING GIST (geom);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_cadastral_features_part_id ON cadastral_features (part_id);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_cadastral_features_type ON cadastral_features (feature_type);")

    # --- 03_topology_and_audit.sql ---
    op.execute(
        """
        ALTER TABLE cadastral_features
            ADD COLUMN IF NOT EXISTS job_id UUID,
            ADD COLUMN IF NOT EXISTS survey_no TEXT,
            ADD COLUMN IF NOT EXISTS ulpin TEXT,
            ADD COLUMN IF NOT EXISTS area_sqm NUMERIC(12, 2),
            ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_cadastral_features_job_id ON cadastral_features (job_id);")
    op.execute(
        """
        UPDATE cadastral_features
        SET area_sqm = ROUND(ST_Area(geom::geography)::numeric, 2)
        WHERE area_sqm IS NULL;
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS topology_flags (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            part_id TEXT NOT NULL,
            feature_a_id UUID NOT NULL REFERENCES cadastral_features(id) ON DELETE CASCADE,
            feature_b_id UUID REFERENCES cadastral_features(id) ON DELETE SET NULL,
            flag_type TEXT NOT NULL CHECK (flag_type IN ('OVERLAP', 'SLIVER', 'SELF_INTERSECTION', 'ENCROACHMENT_ROAD')),
            severity TEXT NOT NULL CHECK (severity IN ('WARNING', 'ERROR')),
            overlap_area_sqm NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            flag_geom geometry(Geometry, 4326),
            resolved BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_topology_flags_geom ON topology_flags USING GIST (flag_geom);")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_topology_flags_part_resolved ON topology_flags (part_id, resolved);"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS parcel_audit_logs (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            feature_id UUID NOT NULL REFERENCES cadastral_features(id) ON DELETE CASCADE,
            editor_id TEXT NOT NULL DEFAULT 'patwari_local',
            action TEXT NOT NULL CHECK (action IN ('VERTEX_EDIT', 'METADATA_UPDATE', 'MERGE', 'DELETE')),
            previous_geom geometry(MultiPolygon, 4326),
            new_geom geometry(MultiPolygon, 4326),
            reason TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_parcel_audit_logs_feature_id ON parcel_audit_logs (feature_id);"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION mvt_cadastral_features(
            z integer,
            x integer,
            y integer,
            query_params json
        )
        RETURNS bytea AS $$
        DECLARE
            mvt bytea;
            target_part_id text := query_params->>'part_id';
        BEGIN
            SELECT INTO mvt ST_AsMVT(tile, 'mvt_cadastral_features', 4096, 'geom')
            FROM (
                SELECT
                    id::text AS id,
                    part_id,
                    feature_type,
                    stage,
                    owner_name,
                    COALESCE(survey_no, '') AS survey_no,
                    COALESCE(area_sqm, 0)::float8 AS area_sqm,
                    COALESCE(confidence_score, 0)::float8 AS confidence_score,
                    routing_tier,
                    has_overlap,
                    is_locked,
                    ST_AsMVTGeom(
                        ST_Transform(geom, 3857),
                        ST_TileEnvelope(z, x, y),
                        4096,
                        64,
                        true
                    ) AS geom
                FROM cadastral_features
                WHERE
                    (target_part_id IS NULL OR target_part_id = '' OR part_id = target_part_id)
                    AND geom && ST_Transform(ST_TileEnvelope(z, x, y), 4326)
                    AND ST_Intersects(geom, ST_Transform(ST_TileEnvelope(z, x, y), 4326))
            ) AS tile
            WHERE geom IS NOT NULL;

            RETURN COALESCE(mvt, ''::bytea);
        END;
        $$ LANGUAGE plpgsql STABLE PARALLEL SAFE;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION mvt_topology_flags(
            z integer,
            x integer,
            y integer,
            query_params json
        )
        RETURNS bytea AS $$
        DECLARE
            mvt bytea;
            target_part_id text := query_params->>'part_id';
        BEGIN
            SELECT INTO mvt ST_AsMVT(tile, 'mvt_topology_flags', 4096, 'geom')
            FROM (
                SELECT
                    id::text AS id,
                    part_id,
                    feature_a_id::text AS feature_a_id,
                    COALESCE(feature_b_id::text, '') AS feature_b_id,
                    flag_type,
                    severity,
                    COALESCE(overlap_area_sqm, 0)::float8 AS overlap_area_sqm,
                    ST_AsMVTGeom(
                        ST_Transform(flag_geom, 3857),
                        ST_TileEnvelope(z, x, y),
                        4096,
                        64,
                        true
                    ) AS geom
                FROM topology_flags
                WHERE
                    resolved = FALSE
                    AND flag_geom IS NOT NULL
                    AND (target_part_id IS NULL OR target_part_id = '' OR part_id = target_part_id)
                    AND flag_geom && ST_Transform(ST_TileEnvelope(z, x, y), 4326)
                    AND ST_Intersects(flag_geom, ST_Transform(ST_TileEnvelope(z, x, y), 4326))
            ) AS tile
            WHERE geom IS NOT NULL;

            RETURN COALESCE(mvt, ''::bytea);
        END;
        $$ LANGUAGE plpgsql STABLE PARALLEL SAFE;
        """
    )


def downgrade() -> None:
    # Deliberately non-destructive: the baseline revision adopts pre-existing
    # tables created by docker-entrypoint-initdb.d. Dropping them here would
    # cause catastrophic data loss on an existing database.
    raise RuntimeError(
        "Refusing to drop baseline tables automatically. "
        "To tear down a disposable dev database, drop the schema explicitly."
    )
