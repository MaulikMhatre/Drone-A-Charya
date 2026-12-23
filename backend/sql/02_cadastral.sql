-- Stage 2: Cadastral features extracted by ONNX inference pipeline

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

CREATE INDEX IF NOT EXISTS idx_cadastral_features_geom
    ON cadastral_features USING GIST (geom);

CREATE INDEX IF NOT EXISTS idx_cadastral_features_part_id
    ON cadastral_features (part_id);

CREATE INDEX IF NOT EXISTS idx_cadastral_features_type
    ON cadastral_features (feature_type);
