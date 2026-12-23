CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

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

CREATE INDEX IF NOT EXISTS idx_imagery_assets_status
    ON imagery_assets (status);

CREATE INDEX IF NOT EXISTS idx_imagery_assets_created_at
    ON imagery_assets (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_imagery_assets_footprint
    ON imagery_assets USING GIST (footprint);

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

CREATE INDEX IF NOT EXISTS idx_processing_jobs_asset_id
    ON processing_jobs (asset_id);

CREATE INDEX IF NOT EXISTS idx_processing_jobs_status
    ON processing_jobs (status);
