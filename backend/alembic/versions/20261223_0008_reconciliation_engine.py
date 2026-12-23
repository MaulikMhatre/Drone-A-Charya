"""Phase 2: Multi-source geospatial reconciliation engine tables.

Revision ID: 20261223_0008
Revises: 20261223_0007
Create Date: 2026-12-23

Strictly additive migration. Preserves all Stage B-F and Phase 1 tables.
Stores versioned reconciliation runs, structured 10-dimension evidence (no
arbitrary composite score), and N:M feature-to-result associations.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "20261223_0008"
down_revision: Union[str, None] = "20261223_0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS reconciliation_runs (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            part_id TEXT NOT NULL,
            feature_category VARCHAR(48) NOT NULL,
            status VARCHAR(48) NOT NULL DEFAULT 'pending',
            algorithm_version VARCHAR(64) NOT NULL DEFAULT 'reconcile_v1.0',
            thresholds_used JSONB NOT NULL DEFAULT '{}'::jsonb,
            selected_reference_source_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            include_ai_features BOOLEAN NOT NULL DEFAULT TRUE,
            include_unverified_crs BOOLEAN NOT NULL DEFAULT FALSE,
            retry_of_run_id UUID REFERENCES reconciliation_runs(id) ON DELETE SET NULL,
            statistics JSONB NOT NULL DEFAULT '{}'::jsonb,
            warnings JSONB NOT NULL DEFAULT '[]'::jsonb,
            error_message TEXT,
            is_test_data BOOLEAN NOT NULL DEFAULT FALSE,
            celery_task_id VARCHAR(255),
            created_by TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

            CONSTRAINT ck_reconcile_runs_category CHECK (
                feature_category IN (
                    'all', 'building', 'road_centreline',
                    'waterbody', 'waterway', 'cadastral_parcel'
                )
            ),
            CONSTRAINT ck_reconcile_runs_status CHECK (
                status IN (
                    'pending', 'running', 'completed',
                    'completed_with_warnings', 'insufficient_data', 'failed'
                )
            )
        );
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_runs_part_status
        ON reconciliation_runs (part_id, status, created_at DESC);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_runs_category
        ON reconciliation_runs (feature_category, is_test_data);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS reconciliation_results (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            reconciliation_run_id UUID NOT NULL REFERENCES reconciliation_runs(id) ON DELETE CASCADE,
            part_id TEXT NOT NULL,
            feature_category VARCHAR(48) NOT NULL,
            match_type VARCHAR(48) NOT NULL,
            discrepancy_type VARCHAR(64) NOT NULL,
            metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
            evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
            explanation TEXT NOT NULL,
            uncertainty TEXT,
            review_status VARCHAR(32) NOT NULL DEFAULT 'pending',
            result_geom geometry(Geometry, 4326),
            is_test_data BOOLEAN NOT NULL DEFAULT FALSE,
            algorithm_version VARCHAR(64) NOT NULL DEFAULT 'reconcile_v1.0',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

            CONSTRAINT ck_reconcile_results_category CHECK (
                feature_category IN (
                    'building', 'road_centreline',
                    'waterbody', 'waterway', 'cadastral_parcel'
                )
            ),
            CONSTRAINT ck_reconcile_results_match_type CHECK (
                match_type IN (
                    'one_to_one', 'one_to_many', 'many_to_one', 'duplicate',
                    'unmatched_ai', 'unmatched_reference', 'ambiguous', 'incomplete_reference'
                )
            ),
            CONSTRAINT ck_reconcile_results_review_status CHECK (
                review_status IN ('pending', 'accepted', 'rejected', 'needs_more_evidence')
            )
        );
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_results_geom
        ON reconciliation_results USING GIST (result_geom);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_results_run_cat
        ON reconciliation_results (reconciliation_run_id, feature_category, discrepancy_type);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_results_part_review
        ON reconciliation_results (part_id, review_status, is_test_data);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS reconciliation_result_features (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            result_id UUID NOT NULL REFERENCES reconciliation_results(id) ON DELETE CASCADE,
            reference_feature_id UUID REFERENCES reference_features(id) ON DELETE SET NULL,
            cadastral_feature_id UUID REFERENCES cadastral_features(id) ON DELETE SET NULL,
            source_id UUID REFERENCES reference_sources(id) ON DELETE SET NULL,
            import_run_id UUID REFERENCES reference_import_runs(id) ON DELETE SET NULL,
            feature_role VARCHAR(48) NOT NULL,
            upstream_source VARCHAR(128),
            upstream_record_id TEXT,
            lineage_info JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

            CONSTRAINT ck_reconcile_rf_has_feature CHECK (
                reference_feature_id IS NOT NULL OR cadastral_feature_id IS NOT NULL
            )
        );
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_rf_result
        ON reconciliation_result_features (result_id);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_rf_ref_feature
        ON reconciliation_result_features (reference_feature_id);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_rf_cad_feature
        ON reconciliation_result_features (cadastral_feature_id);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_reconcile_rf_upstream
        ON reconciliation_result_features (upstream_source, upstream_record_id);
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_reconcile_rf_upstream;")
    op.execute("DROP INDEX IF EXISTS idx_reconcile_rf_cad_feature;")
    op.execute("DROP INDEX IF EXISTS idx_reconcile_rf_ref_feature;")
    op.execute("DROP INDEX IF EXISTS idx_reconcile_rf_result;")
    op.execute("DROP TABLE IF EXISTS reconciliation_result_features;")

    op.execute("DROP INDEX IF EXISTS idx_reconcile_results_part_review;")
    op.execute("DROP INDEX IF EXISTS idx_reconcile_results_run_cat;")
    op.execute("DROP INDEX IF EXISTS idx_reconcile_results_geom;")
    op.execute("DROP TABLE IF EXISTS reconciliation_results;")

    op.execute("DROP INDEX IF EXISTS idx_reconcile_runs_category;")
    op.execute("DROP INDEX IF EXISTS idx_reconcile_runs_part_status;")
    op.execute("DROP TABLE IF EXISTS reconciliation_runs;")
