-- Stage 2.5 & Stage 3: Topology QA flags, immutable audit logs, and scoped Martin MVT functions

-- 1. Extend cadastral_features with review/editing metadata columns
ALTER TABLE cadastral_features
    ADD COLUMN IF NOT EXISTS job_id UUID,
    ADD COLUMN IF NOT EXISTS survey_no TEXT,
    ADD COLUMN IF NOT EXISTS ulpin TEXT,
    ADD COLUMN IF NOT EXISTS area_sqm NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE INDEX IF NOT EXISTS idx_cadastral_features_job_id
    ON cadastral_features (job_id);

UPDATE cadastral_features
SET area_sqm = ROUND(ST_Area(geom::geography)::numeric, 2)
WHERE area_sqm IS NULL;

-- 2. Topology QA flags table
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

CREATE INDEX IF NOT EXISTS idx_topology_flags_geom
    ON topology_flags USING GIST (flag_geom);

CREATE INDEX IF NOT EXISTS idx_topology_flags_part_resolved
    ON topology_flags (part_id, resolved);

-- 3. Immutable audit logs for Stage 3 WebGIS editing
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

CREATE INDEX IF NOT EXISTS idx_parcel_audit_logs_feature_id
    ON parcel_audit_logs (feature_id);

-- 4. Scoped Martin MVT SQL function for cadastral features (filtered by part_id inside Postgres)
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

-- 5. Scoped Martin MVT SQL function for unresolved topology flags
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
