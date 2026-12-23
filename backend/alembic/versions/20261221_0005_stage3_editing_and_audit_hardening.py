"""Stage 3 editing studio hardening: versioning, append-only audit, and scoped MVT.

Revision ID: 20261221_0005
Revises: 20261221_0004
Create Date: 2026-12-21

- Adds cadastral_features.version for optimistic concurrency (HTTP 409).
- Makes parcel_audit_logs append-only (DB trigger blocking UPDATE/DELETE) and
  drops ON DELETE CASCADE so audit history survives feature deletion.
- Adds attribute snapshot columns (previous_attributes, new_attributes,
  part_id, feature_version) to parcel_audit_logs.
- Removes PII (owner_name, survey_no) from public mvt_cadastral_features tiles.
- Filters is_active = TRUE in mvt_topology_flags tiles.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261221_0005"
down_revision: Union[str, None] = "20261221_0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Feature versioning for optimistic concurrency control
    op.execute(
        """
        ALTER TABLE cadastral_features
            ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_cadastral_features_version_positive'
            ) THEN
                ALTER TABLE cadastral_features
                    ADD CONSTRAINT ck_cadastral_features_version_positive
                    CHECK (version >= 1);
            END IF;
        END $$;
        """
    )

    # 2. Durable append-only audit log (survives feature deletion!)
    op.execute(
        "ALTER TABLE parcel_audit_logs DROP CONSTRAINT IF EXISTS parcel_audit_logs_feature_id_fkey;"
    )
    op.execute(
        """
        ALTER TABLE parcel_audit_logs
            ADD COLUMN IF NOT EXISTS part_id TEXT,
            ADD COLUMN IF NOT EXISTS feature_version INTEGER,
            ADD COLUMN IF NOT EXISTS previous_attributes JSONB NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN IF NOT EXISTS new_attributes JSONB NOT NULL DEFAULT '{}'::jsonb;
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_parcel_audit_logs_part_id ON parcel_audit_logs (part_id);"
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_parcel_audit_logs_feature_created
        ON parcel_audit_logs (feature_id, created_at DESC);
        """
    )

    # Trigger enforcing append-only immutability on parcel_audit_logs
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_parcel_audit_logs_append_only()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'parcel_audit_logs is append-only; % operations are forbidden', TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_parcel_audit_logs_append_only ON parcel_audit_logs;"
    )
    op.execute(
        """
        CREATE TRIGGER trg_parcel_audit_logs_append_only
            BEFORE UPDATE OR DELETE ON parcel_audit_logs
            FOR EACH ROW
            EXECUTE FUNCTION enforce_parcel_audit_logs_append_only();
        """
    )

    # 3. Public MVT vector tiles: remove PII (owner_name, survey_no) and add version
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
        $$ LANGUAGE plpgsql STABLE PARALLEL SAFE;
        """
    )

    # 4. Topology flags MVT: filter active unresolved flags and include review metadata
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
            bbox_3857 geometry := ST_TileEnvelope(z, x, y);
            bbox_4326 geometry := ST_Transform(bbox_3857, 4326);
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
                    source,
                    review_status,
                    COALESCE(rule_code, '') AS rule_code,
                    COALESCE(overlap_area_sqm, 0)::float8 AS overlap_area_sqm,
                    ST_AsMVTGeom(
                        ST_Transform(flag_geom, 3857),
                        bbox_3857,
                        4096,
                        64,
                        true
                    ) AS geom
                FROM topology_flags
                WHERE
                    resolved = FALSE
                    AND is_active = TRUE
                    AND flag_geom IS NOT NULL
                    AND (target_part_id IS NULL OR target_part_id = '' OR part_id = target_part_id)
                    AND flag_geom && bbox_4326
                    AND ST_Intersects(flag_geom, bbox_4326)
            ) AS tile
            WHERE geom IS NOT NULL;

            RETURN COALESCE(mvt, ''::bytea);
        END;
        $$ LANGUAGE plpgsql STABLE PARALLEL SAFE;
        """
    )


def downgrade() -> None:
    # Restore original MVT functions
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

    op.execute("DROP TRIGGER IF EXISTS trg_parcel_audit_logs_append_only ON parcel_audit_logs;")
    op.execute("DROP FUNCTION IF EXISTS enforce_parcel_audit_logs_append_only();")
    op.execute("DROP INDEX IF EXISTS idx_parcel_audit_logs_feature_created;")
    op.execute("DROP INDEX IF EXISTS idx_parcel_audit_logs_part_id;")
    op.execute(
        """
        ALTER TABLE parcel_audit_logs
            DROP COLUMN IF EXISTS new_attributes,
            DROP COLUMN IF EXISTS previous_attributes,
            DROP COLUMN IF EXISTS feature_version,
            DROP COLUMN IF EXISTS part_id;
        """
    )
    op.execute(
        """
        ALTER TABLE cadastral_features
            DROP CONSTRAINT IF EXISTS ck_cadastral_features_version_positive,
            DROP COLUMN IF EXISTS version;
        """
    )
