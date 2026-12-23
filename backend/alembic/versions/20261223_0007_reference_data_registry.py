"""Multi-source reference data registry, import provenance, and normalized features.

Revision ID: 20261223_0007
Revises: 20261221_0006
Create Date: 2026-12-23

Strictly additive migration. Does NOT alter any Stage B-F table or migration.
Stores original, unedited properties/geometry alongside normalized EPSG:4326
geometries, keeping evidence dimensions separate (no arbitrary combined score).
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261223_0007"
down_revision: Union[str, None] = "20261221_0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS reference_sources (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            source_key VARCHAR(128) NOT NULL UNIQUE,
            display_name VARCHAR(256) NOT NULL,
            category VARCHAR(48) NOT NULL,
            format VARCHAR(32) NOT NULL,
            source_uri TEXT NOT NULL,
            source_sha256 VARCHAR(64),
            dataset_version VARCHAR(128),

            -- Separate, non-aggregated evidence dimensions (NO combined reliability score)
            source_authority VARCHAR(48) NOT NULL DEFAULT 'unknown',
            positional_accuracy_class VARCHAR(48) NOT NULL DEFAULT 'unknown',
            publication_date DATE,
            data_epoch_start DATE,
            data_epoch_end DATE,
            freshness_notes TEXT,
            geometry_quality_status VARCHAR(48) NOT NULL DEFAULT 'pending',
            upstream_lineage VARCHAR(128) NOT NULL DEFAULT 'unknown',

            -- Legal & CRS provenance
            license TEXT,
            attribution TEXT,
            declared_crs VARCHAR(128),
            coverage_bounds geometry(Polygon, 4326),
            native_min_zoom INTEGER,
            native_max_zoom INTEGER,

            -- Lifecycle & test isolation
            validation_status VARCHAR(48) NOT NULL DEFAULT 'registered',
            record_purpose VARCHAR(32) NOT NULL DEFAULT 'persistent_reference',
            is_test_data BOOLEAN NOT NULL DEFAULT FALSE,
            metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,

            created_by TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

            CONSTRAINT ck_ref_sources_category CHECK (
                category IN (
                    'cadastral_parcel', 'building', 'road_centreline', 'road_surface',
                    'road_row', 'waterbody', 'waterway', 'land_cover', 'admin_boundary'
                )
            ),
            CONSTRAINT ck_ref_sources_format CHECK (
                format IN ('pmtiles', 'geojson', 'geopackage', 'geoparquet')
            ),
            CONSTRAINT ck_ref_sources_authority CHECK (
                source_authority IN (
                    'official_statutory', 'official_admin', 'external_community',
                    'external_ml', 'demo_fixture', 'ai_prediction', 'unknown'
                )
            ),
            CONSTRAINT ck_ref_sources_pos_accuracy CHECK (
                positional_accuracy_class IN (
                    'survey_grade', 'uav_cm', 'satellite_submeter',
                    'generalized_admin', 'unverified', 'unknown'
                )
            ),
            CONSTRAINT ck_ref_sources_geom_quality CHECK (
                geometry_quality_status IN (
                    'pending', 'validated', 'issues_detected',
                    'rejected_crs', 'tile_clipping_warning'
                )
            ),
            CONSTRAINT ck_ref_sources_purpose CHECK (
                record_purpose IN ('persistent_reference', 'integration_test')
            )
        );
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ref_sources_coverage_bounds
        ON reference_sources USING GIST (coverage_bounds);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ref_sources_category_purpose
        ON reference_sources (category, is_test_data);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS reference_import_runs (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            source_id UUID NOT NULL REFERENCES reference_sources(id) ON DELETE CASCADE,
            part_id TEXT,
            target_bbox geometry(Polygon, 4326),
            extraction_zoom INTEGER,
            extraction_method VARCHAR(48) NOT NULL,
            layer_filter_json JSONB NOT NULL DEFAULT '{}'::jsonb,

            status VARCHAR(48) NOT NULL DEFAULT 'queued',
            coverage_status VARCHAR(48) NOT NULL DEFAULT 'unknown',
            authoritative_completeness VARCHAR(48) NOT NULL DEFAULT 'unknown',
            completeness_notes TEXT,

            source_sha256_before VARCHAR(64),
            source_sha256_after VARCHAR(64),

            tiles_checked INTEGER NOT NULL DEFAULT 0,
            tiles_with_data INTEGER NOT NULL DEFAULT 0,
            features_read INTEGER NOT NULL DEFAULT 0,
            features_imported INTEGER NOT NULL DEFAULT 0,
            features_skipped_duplicate INTEGER NOT NULL DEFAULT 0,
            features_skipped_invalid INTEGER NOT NULL DEFAULT 0,
            features_skipped_filtered INTEGER NOT NULL DEFAULT 0,
            features_skipped_outside_aoi INTEGER NOT NULL DEFAULT 0,
            possible_clipping_count INTEGER NOT NULL DEFAULT 0,
            generalized_count INTEGER NOT NULL DEFAULT 0,

            lineage_breakdown_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            warnings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            error_message TEXT,

            is_test_data BOOLEAN NOT NULL DEFAULT FALSE,
            celery_task_id VARCHAR(255),
            created_by TEXT NOT NULL,
            started_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

            CONSTRAINT ck_ref_imports_status CHECK (
                status IN (
                    'queued', 'running', 'completed', 'failed',
                    'rejected_invalid_crs', 'rejected_policy', 'skipped_no_coverage'
                )
            ),
            CONSTRAINT ck_ref_imports_coverage CHECK (
                coverage_status IN (
                    'unknown', 'full', 'partial', 'empty_tiles', 'out_of_scope', 'no_coverage'
                )
            ),
            CONSTRAINT ck_ref_imports_auth_completeness CHECK (
                authoritative_completeness IN (
                    'unknown', 'unverified', 'incomplete', 'partial', 'verified_complete'
                )
            )
        );
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ref_imports_source_status
        ON reference_import_runs (source_id, status, created_at DESC);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ref_imports_part_id
        ON reference_import_runs (part_id);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS reference_features (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            source_id UUID NOT NULL REFERENCES reference_sources(id) ON DELETE CASCADE,
            import_run_id UUID NOT NULL REFERENCES reference_import_runs(id) ON DELETE CASCADE,
            part_id TEXT,

            source_feature_id TEXT,
            feature_fingerprint VARCHAR(64) NOT NULL,
            category VARCHAR(48) NOT NULL,

            -- Upstream lineage tracking (deduplicates conflated/repackaged datasets)
            upstream_source VARCHAR(128) NOT NULL DEFAULT 'unknown',
            upstream_record_id TEXT,
            source_layer TEXT,

            -- Immutable original representation (never overwritten)
            original_crs VARCHAR(128),
            crs_declared_missing BOOLEAN NOT NULL DEFAULT FALSE,
            original_geom_geojson JSONB NOT NULL,
            original_properties JSONB NOT NULL DEFAULT '{}'::jsonb,

            -- Normalized spatial representation (EPSG:4326)
            normalized_geom geometry(Geometry, 4326) NOT NULL,
            geom_type VARCHAR(32) NOT NULL,
            is_valid BOOLEAN NOT NULL DEFAULT TRUE,
            validation_reason TEXT,

            -- PMTiles extraction & heuristic quality safeguards
            extraction_zoom INTEGER,
            tile_zxy VARCHAR(32),
            tile_extent INTEGER,
            possible_tile_clipping BOOLEAN NOT NULL DEFAULT FALSE,
            clipping_note TEXT,
            is_generalized BOOLEAN NOT NULL DEFAULT FALSE,
            tile_completeness_status VARCHAR(48) NOT NULL DEFAULT 'unknown',
            authoritative_completeness VARCHAR(48) NOT NULL DEFAULT 'unverified',
            completeness_notes TEXT,

            -- Temporal & metric descriptors (computed in projected UTM CRS when possible)
            source_date DATE,
            metric_crs VARCHAR(32),
            area_sqm NUMERIC(14, 3),
            length_m NUMERIC(14, 3),
            perimeter_m NUMERIC(14, 3),

            is_test_data BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

            CONSTRAINT ck_ref_features_tile_completeness CHECK (
                tile_completeness_status IN (
                    'unknown', 'no_edge_contact_observed', 'possible_clipping',
                    'generalized', 'possible_clipping_and_generalized', 'direct_vector'
                )
            ),
            CONSTRAINT ck_ref_features_auth_completeness CHECK (
                authoritative_completeness IN (
                    'unknown', 'unverified', 'incomplete', 'partial', 'verified_complete'
                )
            )
        );
        """
    )

    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_reference_features_source_fp
        ON reference_features (source_id, feature_fingerprint);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ref_features_geom
        ON reference_features USING GIST (normalized_geom);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ref_features_part_category
        ON reference_features (part_id, category);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ref_features_upstream
        ON reference_features (upstream_source, upstream_record_id);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ref_features_import_run
        ON reference_features (import_run_id);
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_ref_features_import_run;")
    op.execute("DROP INDEX IF EXISTS idx_ref_features_upstream;")
    op.execute("DROP INDEX IF EXISTS idx_ref_features_part_category;")
    op.execute("DROP INDEX IF EXISTS idx_ref_features_geom;")
    op.execute("DROP INDEX IF EXISTS uq_reference_features_source_fp;")
    op.execute("DROP TABLE IF EXISTS reference_features;")

    op.execute("DROP INDEX IF EXISTS idx_ref_imports_part_id;")
    op.execute("DROP INDEX IF EXISTS idx_ref_imports_source_status;")
    op.execute("DROP TABLE IF EXISTS reference_import_runs;")

    op.execute("DROP INDEX IF EXISTS idx_ref_sources_category_purpose;")
    op.execute("DROP INDEX IF EXISTS idx_ref_sources_coverage_bounds;")
    op.execute("DROP TABLE IF EXISTS reference_sources;")
