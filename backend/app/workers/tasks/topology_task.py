"""Stage 2.5 PostGIS Topology QA task (hardened, non-destructive, idempotent).

Machine-generated findings produced here are review candidates ONLY and do NOT
establish legal ownership or legally valid cadastral boundaries. Authorized
human verification is required before finalization.
"""

from datetime import datetime, timezone
import json
import logging
from typing import Dict, Optional
from uuid import uuid4

import psycopg
import redis

from app.core.config import get_settings
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

RULES_VERSION = "v2.0"
_RETRYABLE_EXCEPTIONS = (ConnectionError, TimeoutError)

# Tunable, domain-specific topology QA thresholds (metric sqm / dimensionless compactness)
QA_CONFIG = {
    "rules_version": RULES_VERSION,
    "parcel_overlap_min_sqm": 0.5,
    "building_overlap_min_sqm": 0.5,
    "building_road_conflict_min_sqm": 1.0,
    "duplicate_iou_threshold": 0.98,
    "sliver_polsby_popper_max": 0.05,
    "sliver_max_area_sqm": 50.0,
    "small_parcel_min_sqm": 2.0,
    "small_building_min_sqm": 1.0,
    "seam_merge_classes": ["ROAD"],
    "gap_detection_enabled": False,
    "gap_detection_note": (
        "Inter-parcel gap detection requires an authoritative outer village/block "
        "extent boundary and is intentionally disabled when unavailable."
    ),
}


def _psycopg_dsn() -> str:
    return get_settings().database_url.replace("postgresql+psycopg://", "postgresql://", 1)


def _publish_progress(redis_client: Optional[redis.Redis], job_id: str, payload: dict) -> None:
    if redis_client is None:
        return
    try:
        redis_client.publish(f"job:{job_id}", json.dumps(payload))
    except Exception:
        logger.debug("Failed to publish Redis progress event", exc_info=True)


def _create_qa_run(conn: psycopg.Connection, qa_run_id: str, job_id: Optional[str], part_id: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO qa_execution_runs (id, job_id, part_id, status, rules_version, config_json)
            VALUES (%s::uuid, %s::uuid, %s, 'running', %s, %s::jsonb)
            """,
            (qa_run_id, job_id, part_id, RULES_VERSION, json.dumps(QA_CONFIG)),
        )
    conn.commit()


def _finish_qa_run(
    conn: psycopg.Connection,
    qa_run_id: str,
    *,
    status: str,
    seam_merged_count: int = 0,
    flags_created: int = 0,
    flags_updated: int = 0,
    flags_preserved: int = 0,
    flags_superseded: int = 0,
    summary_json: Optional[dict] = None,
    error_message: Optional[str] = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE qa_execution_runs
            SET status = %s,
                seam_merged_count = %s,
                flags_created = %s,
                flags_updated = %s,
                flags_preserved = %s,
                flags_superseded = %s,
                summary_json = COALESCE(%s::jsonb, summary_json),
                error_message = COALESCE(%s, error_message),
                completed_at = NOW(),
                updated_at = NOW()
            WHERE id = %s::uuid
            """,
            (
                status,
                seam_merged_count,
                flags_created,
                flags_updated,
                flags_preserved,
                flags_superseded,
                json.dumps(summary_json) if summary_json is not None else None,
                error_message,
                qa_run_id,
            ),
        )
    conn.commit()


def _merge_road_seams_preserving_ids(conn: psycopg.Connection, part_id: str) -> int:
    """Dissolves touching/overlapping unedited ROAD seam fragments with deterministic survivor IDs.

    Safety guarantees:
    - Never merges PARCEL or BUILDING features (adjacent row houses and parcels sharing a
      boundary are legitimate distinct objects).
    - Never modifies locked features, MAP_2_GT human-edited features, features with audit logs,
      or features referenced by MANUAL/reviewed/resolved topology flags.
    - Preserves the deterministic survivor UUID (largest area_sqm, tie-broken by id::text)
      and updates it in place rather than deleting and minting new UUIDs on every run.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH eligible AS (
                SELECT
                    cf.id,
                    cf.geom,
                    cf.confidence_score,
                    COALESCE(cf.area_sqm, ST_Area(cf.geom::geography)) AS area_w
                FROM cadastral_features cf
                WHERE cf.part_id = %s
                  AND cf.stage = 'MAP_1_AI'
                  AND cf.feature_type = 'ROAD'
                  AND cf.is_locked = FALSE
                  AND cf.is_superseded = FALSE
                  AND ST_IsValid(cf.geom)
                  AND NOT EXISTS (
                      SELECT 1 FROM parcel_audit_logs pal WHERE pal.feature_id = cf.id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM reconciliation_result_features rrf
                      WHERE rrf.cadastral_feature_id = cf.id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM publication_snapshot_features psf
                      WHERE psf.feature_id = cf.id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM topology_flags tf
                      WHERE (tf.feature_a_id = cf.id OR tf.feature_b_id = cf.id)
                        AND (
                            tf.source = 'MANUAL'
                            OR tf.resolved = TRUE
                            OR tf.review_status <> 'OPEN'
                            OR tf.reviewed_at IS NOT NULL
                        )
                  )
            ),
            clustered AS (
                SELECT
                    id,
                    geom,
                    confidence_score,
                    area_w,
                    ST_ClusterDBSCAN(geom, eps := 0.0, minpoints := 1) OVER () AS cid
                FROM eligible
            ),
            cluster_sizes AS (
                SELECT cid, COUNT(*) AS cnt
                FROM clustered
                GROUP BY cid
                HAVING COUNT(*) > 1
            ),
            ranked AS (
                SELECT
                    c.cid,
                    c.id,
                    c.geom,
                    c.confidence_score,
                    c.area_w,
                    ROW_NUMBER() OVER (
                        PARTITION BY c.cid
                        ORDER BY c.area_w DESC, c.id::text ASC
                    ) AS rn
                FROM clustered c
                JOIN cluster_sizes cs ON cs.cid = c.cid
            ),
            merged AS (
                SELECT
                    cid,
                    MAX(CASE WHEN rn = 1 THEN id::text END)::uuid AS survivor_id,
                    ST_Multi(ST_MakeValid(ST_Union(geom))) AS merged_geom,
                    ROUND(
                        (
                            SUM(confidence_score * GREATEST(area_w, 1.0))
                            / NULLIF(SUM(GREATEST(area_w, 1.0)), 0)
                        )::numeric,
                        3
                    ) AS weighted_conf
                FROM ranked
                GROUP BY cid
            ),
            updated_survivors AS (
                UPDATE cadastral_features cf
                SET geom = m.merged_geom,
                    area_sqm = ROUND(ST_Area(m.merged_geom::geography)::numeric, 2),
                    confidence_score = m.weighted_conf,
                    routing_tier = CASE
                        WHEN m.weighted_conf >= 0.85 THEN 'HIGH'
                        WHEN m.weighted_conf >= 0.60 THEN 'MEDIUM'
                        ELSE 'LOW'
                    END,
                    updated_at = NOW()
                FROM merged m
                WHERE cf.id = m.survivor_id
                  AND m.merged_geom IS NOT NULL
                  AND NOT ST_IsEmpty(m.merged_geom)
                RETURNING cf.id
            ),
            deleted_fragments AS (
                DELETE FROM cadastral_features cf
                USING ranked r
                JOIN merged m ON m.cid = r.cid
                WHERE cf.id = r.id
                  AND r.rn > 1
                  AND m.survivor_id IN (SELECT id FROM updated_survivors)
                RETURNING cf.id
            )
            SELECT COUNT(*) FROM deleted_fragments
            """,
            (part_id,),
        )
        row = cur.fetchone()
        return int(row[0]) if row else 0


def _reconcile_machine_flags(
    conn: psycopg.Connection,
    part_id: str,
    qa_run_id: str,
) -> Dict[str, object]:
    """Computes domain-specific QA findings and reconciles them idempotently.

    - Upserts MACHINE findings by deterministic flag_fingerprint without ever overwriting
      human review fields (resolved, review_status, review_note, reviewed_by, reviewed_at).
    - Preserves MANUAL flags unconditionally.
    - Deletes only stale, unreviewed, unresolved MACHINE flags; marks stale reviewed/resolved
      MACHINE flags as is_active = FALSE so history survives.
    """
    upsert_sql = """
        INSERT INTO topology_flags (
            part_id, feature_a_id, feature_b_id, flag_type, severity,
            overlap_area_sqm, flag_geom, resolved, source, review_status,
            rule_code, flag_fingerprint, qa_run_id, is_active, details_json, updated_at
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, FALSE, 'MACHINE', 'OPEN',
            %s, %s, %s::uuid, TRUE, %s::jsonb, NOW()
        )
        ON CONFLICT (flag_fingerprint)
            WHERE source = 'MACHINE' AND flag_fingerprint IS NOT NULL
        DO UPDATE SET
            severity = EXCLUDED.severity,
            overlap_area_sqm = EXCLUDED.overlap_area_sqm,
            flag_geom = EXCLUDED.flag_geom,
            rule_code = EXCLUDED.rule_code,
            qa_run_id = EXCLUDED.qa_run_id,
            is_active = TRUE,
            details_json = EXCLUDED.details_json,
            updated_at = NOW()
        RETURNING (xmax = 0) AS inserted
    """

    def _run_upsert_query(cur, select_sql: str, params: tuple) -> tuple[int, int]:
        cur.execute(
            f"""
            WITH candidates AS (
                {select_sql}
            ),
            upserted AS (
                INSERT INTO topology_flags (
                    part_id, feature_a_id, feature_b_id, flag_type, severity,
                    overlap_area_sqm, flag_geom, resolved, source, review_status,
                    rule_code, flag_fingerprint, qa_run_id, is_active, details_json, updated_at
                )
                SELECT
                    c.part_id, c.feature_a_id, c.feature_b_id, c.flag_type, c.severity,
                    c.overlap_area_sqm, c.flag_geom, FALSE, 'MACHINE', 'OPEN',
                    c.rule_code, c.flag_fingerprint, %s::uuid, TRUE, c.details_json, NOW()
                FROM candidates c
                ON CONFLICT (flag_fingerprint)
                    WHERE source = 'MACHINE' AND flag_fingerprint IS NOT NULL
                DO UPDATE SET
                    severity = EXCLUDED.severity,
                    overlap_area_sqm = EXCLUDED.overlap_area_sqm,
                    flag_geom = EXCLUDED.flag_geom,
                    rule_code = EXCLUDED.rule_code,
                    qa_run_id = EXCLUDED.qa_run_id,
                    is_active = TRUE,
                    details_json = EXCLUDED.details_json,
                    updated_at = NOW()
                RETURNING (xmax = 0) AS was_inserted
            )
            SELECT
                COUNT(*) FILTER (WHERE was_inserted) AS inserted_count,
                COUNT(*) FILTER (WHERE NOT was_inserted) AS updated_count
            FROM upserted
            """,
            (*params, qa_run_id),
        )
        ins, upd = cur.fetchone()
        return int(ins or 0), int(upd or 0)

    del upsert_sql  # helper uses set-based SQL CTE directly without loading geometries into Python
    created_total = 0
    updated_total = 0

    with conn.cursor() as cur:
        # 1. Invalid geometries / self-intersections (all feature types)
        ins, upd = _run_upsert_query(
            cur,
            """
            SELECT
                cf.part_id,
                cf.id AS feature_a_id,
                NULL::uuid AS feature_b_id,
                CASE
                    WHEN ST_IsValidReason(cf.geom) ILIKE '%%self-intersection%%'
                    THEN 'SELF_INTERSECTION'
                    ELSE 'INVALID_GEOMETRY'
                END AS flag_type,
                'ERROR' AS severity,
                0.00::numeric(10, 2) AS overlap_area_sqm,
                NULLIF(ST_CollectionExtract(ST_MakeValid(cf.geom), 3), ST_GeomFromText('MULTIPOLYGON EMPTY', 4326)) AS flag_geom,
                CASE
                    WHEN ST_IsValidReason(cf.geom) ILIKE '%%self-intersection%%'
                    THEN 'QA_INVALID_SELF_INTERSECTION'
                    ELSE 'QA_INVALID_GEOMETRY'
                END AS rule_code,
                md5(
                    cf.part_id || '|' ||
                    CASE
                        WHEN ST_IsValidReason(cf.geom) ILIKE '%%self-intersection%%'
                        THEN 'SELF_INTERSECTION'
                        ELSE 'INVALID_GEOMETRY'
                    END || '|' || cf.id::text || '|'
                ) AS flag_fingerprint,
                jsonb_build_object(
                    'reason', ST_IsValidReason(cf.geom),
                    'feature_type', cf.feature_type
                ) AS details_json
            FROM cadastral_features cf
            WHERE cf.part_id = %s
              AND cf.is_superseded = FALSE
              AND NOT ST_IsValid(cf.geom)
            """,
            (part_id,),
        )
        created_total += ins
        updated_total += upd

        # 2. Sliver candidates (PARCEL & BUILDING only — excludes linear ROAD/WATER)
        ins, upd = _run_upsert_query(
            cur,
            """
            SELECT
                m.part_id,
                m.id AS feature_a_id,
                NULL::uuid AS feature_b_id,
                'SLIVER' AS flag_type,
                'WARNING' AS severity,
                ROUND(m.area_m2::numeric, 2) AS overlap_area_sqm,
                m.geom AS flag_geom,
                'QA_SLIVER_CANDIDATE' AS rule_code,
                md5(m.part_id || '|SLIVER|' || m.id::text || '|') AS flag_fingerprint,
                jsonb_build_object(
                    'feature_type', m.feature_type,
                    'polsby_popper', ROUND(m.pp::numeric, 4),
                    'area_sqm', ROUND(m.area_m2::numeric, 2)
                ) AS details_json
            FROM (
                SELECT
                    cf.part_id,
                    cf.id,
                    cf.feature_type,
                    cf.geom,
                    ST_Area(cf.geom::geography) AS area_m2,
                    (4.0 * PI() * ST_Area(cf.geom::geography))
                        / NULLIF(POWER(ST_Perimeter(cf.geom::geography), 2), 0) AS pp
                FROM cadastral_features cf
                WHERE cf.part_id = %s
                  AND cf.is_superseded = FALSE
                  AND cf.feature_type IN ('PARCEL', 'BUILDING')
                  AND ST_IsValid(cf.geom)
            ) m
            WHERE m.area_m2 > 0
              AND m.area_m2 < %s
              AND m.pp < %s
            """,
            (part_id, QA_CONFIG["sliver_max_area_sqm"], QA_CONFIG["sliver_polsby_popper_max"]),
        )
        created_total += ins
        updated_total += upd

        # 3. Tiny isolated fragment candidates (review only; never auto-deleted)
        ins, upd = _run_upsert_query(
            cur,
            """
            SELECT
                m.part_id,
                m.id AS feature_a_id,
                NULL::uuid AS feature_b_id,
                'SMALL_FRAGMENT' AS flag_type,
                'WARNING' AS severity,
                ROUND(m.area_m2::numeric, 2) AS overlap_area_sqm,
                m.geom AS flag_geom,
                'QA_SMALL_FRAGMENT' AS rule_code,
                md5(m.part_id || '|SMALL_FRAGMENT|' || m.id::text || '|') AS flag_fingerprint,
                jsonb_build_object(
                    'feature_type', m.feature_type,
                    'area_sqm', ROUND(m.area_m2::numeric, 2)
                ) AS details_json
            FROM (
                SELECT
                    cf.part_id,
                    cf.id,
                    cf.feature_type,
                    cf.geom,
                    ST_Area(cf.geom::geography) AS area_m2
                FROM cadastral_features cf
                WHERE cf.part_id = %s
                  AND cf.is_superseded = FALSE
                  AND cf.feature_type IN ('PARCEL', 'BUILDING')
                  AND ST_IsValid(cf.geom)
            ) m
            WHERE (m.feature_type = 'PARCEL' AND m.area_m2 < %s)
               OR (m.feature_type = 'BUILDING' AND m.area_m2 < %s)
            """,
            (part_id, QA_CONFIG["small_parcel_min_sqm"], QA_CONFIG["small_building_min_sqm"]),
        )
        created_total += ins
        updated_total += upd

        # 4. Pairwise domain-specific checks (single ST_Intersection computation per candidate pair!)
        # Explicitly EXCLUDES normal relationships:
        #   - BUILDING inside/overlapping PARCEL
        #   - ROAD crossing/overlapping PARCEL
        #   - Shared boundaries (ST_Touches)
        ins, upd = _run_upsert_query(
            cur,
            """
            WITH pairs AS (
                SELECT
                    a.part_id,
                    a.id AS feature_a_id,
                    b.id AS feature_b_id,
                    a.feature_type AS type_a,
                    b.feature_type AS type_b,
                    ST_CollectionExtract(ST_Intersection(a.geom, b.geom), 3) AS inter_geom,
                    ST_Area(a.geom::geography) AS area_a,
                    ST_Area(b.geom::geography) AS area_b
                FROM cadastral_features a
                JOIN cadastral_features b
                  ON a.part_id = b.part_id
                 AND a.id < b.id
                 AND a.geom && b.geom
                 AND ST_Intersects(a.geom, b.geom)
                 AND NOT ST_Touches(a.geom, b.geom)
                WHERE a.part_id = %s
                  AND a.is_superseded = FALSE
                  AND b.is_superseded = FALSE
                  AND ST_IsValid(a.geom)
                  AND ST_IsValid(b.geom)
                  AND (
                      (a.feature_type = 'PARCEL' AND b.feature_type = 'PARCEL')
                      OR (a.feature_type = 'BUILDING' AND b.feature_type = 'BUILDING')
                      OR (a.feature_type = 'BUILDING' AND b.feature_type = 'ROAD')
                      OR (a.feature_type = 'ROAD' AND b.feature_type = 'BUILDING')
                  )
            ),
            measured AS (
                SELECT
                    part_id,
                    feature_a_id,
                    feature_b_id,
                    type_a,
                    type_b,
                    inter_geom,
                    ST_Area(inter_geom::geography) AS inter_area,
                    ST_Area(inter_geom::geography) / NULLIF(GREATEST(area_a + area_b - ST_Area(inter_geom::geography), 0.0001), 0) AS iou
                FROM pairs
                WHERE inter_geom IS NOT NULL AND NOT ST_IsEmpty(inter_geom)
            ),
            classified AS (
                SELECT
                    part_id,
                    feature_a_id,
                    feature_b_id,
                    inter_area,
                    inter_geom,
                    iou,
                    type_a,
                    type_b,
                    CASE
                        WHEN type_a = type_b AND iou >= %s THEN 'DUPLICATE_GEOM'
                        WHEN type_a = 'PARCEL' AND type_b = 'PARCEL' AND inter_area > %s THEN 'OVERLAP'
                        WHEN type_a = 'BUILDING' AND type_b = 'BUILDING' AND inter_area > %s THEN 'OVERLAP'
                        WHEN ((type_a = 'BUILDING' AND type_b = 'ROAD') OR (type_a = 'ROAD' AND type_b = 'BUILDING'))
                             AND inter_area > %s THEN 'ENCROACHMENT_ROAD'
                        ELSE NULL
                    END AS flag_type,
                    CASE
                        WHEN type_a = type_b AND iou >= %s THEN 'ERROR'
                        WHEN type_a = 'PARCEL' AND type_b = 'PARCEL' AND inter_area > %s THEN 'ERROR'
                        WHEN type_a = 'BUILDING' AND type_b = 'BUILDING' AND inter_area > %s THEN 'WARNING'
                        WHEN ((type_a = 'BUILDING' AND type_b = 'ROAD') OR (type_a = 'ROAD' AND type_b = 'BUILDING'))
                             AND inter_area > %s THEN 'WARNING'
                        ELSE NULL
                    END AS severity,
                    CASE
                        WHEN type_a = type_b AND iou >= %s THEN 'QA_DUPLICATE_GEOM'
                        WHEN type_a = 'PARCEL' AND type_b = 'PARCEL' AND inter_area > %s THEN 'QA_PARCEL_OVERLAP'
                        WHEN type_a = 'BUILDING' AND type_b = 'BUILDING' AND inter_area > %s THEN 'QA_BUILDING_OVERLAP'
                        WHEN ((type_a = 'BUILDING' AND type_b = 'ROAD') OR (type_a = 'ROAD' AND type_b = 'BUILDING'))
                             AND inter_area > %s THEN 'QA_BUILDING_ROAD_CONFLICT'
                        ELSE NULL
                    END AS rule_code
                FROM measured
            )
            SELECT
                part_id,
                feature_a_id,
                feature_b_id,
                flag_type,
                severity,
                ROUND(inter_area::numeric, 2) AS overlap_area_sqm,
                inter_geom AS flag_geom,
                rule_code,
                md5(
                    part_id || '|' || flag_type || '|' ||
                    LEAST(feature_a_id::text, feature_b_id::text) || '|' ||
                    GREATEST(feature_a_id::text, feature_b_id::text)
                ) AS flag_fingerprint,
                jsonb_build_object(
                    'type_a', type_a,
                    'type_b', type_b,
                    'intersection_area_sqm', ROUND(inter_area::numeric, 2),
                    'iou', ROUND(COALESCE(iou, 0)::numeric, 4),
                    'legal_determination', FALSE
                ) AS details_json
            FROM classified
            WHERE flag_type IS NOT NULL
            """,
            (
                part_id,
                QA_CONFIG["duplicate_iou_threshold"],
                QA_CONFIG["parcel_overlap_min_sqm"],
                QA_CONFIG["building_overlap_min_sqm"],
                QA_CONFIG["building_road_conflict_min_sqm"],
                QA_CONFIG["duplicate_iou_threshold"],
                QA_CONFIG["parcel_overlap_min_sqm"],
                QA_CONFIG["building_overlap_min_sqm"],
                QA_CONFIG["building_road_conflict_min_sqm"],
                QA_CONFIG["duplicate_iou_threshold"],
                QA_CONFIG["parcel_overlap_min_sqm"],
                QA_CONFIG["building_overlap_min_sqm"],
                QA_CONFIG["building_road_conflict_min_sqm"],
            ),
        )
        created_total += ins
        updated_total += upd

        # 5. Reconcile stale MACHINE flags WITHOUT deleting resolved/reviewed/manual history
        cur.execute(
            """
            DELETE FROM topology_flags
            WHERE part_id = %s
              AND source = 'MACHINE'
              AND (qa_run_id IS NULL OR qa_run_id <> %s::uuid)
              AND resolved = FALSE
              AND review_status = 'OPEN'
              AND reviewed_at IS NULL
            """,
            (part_id, qa_run_id),
        )
        deleted_stale = cur.rowcount or 0

        cur.execute(
            """
            UPDATE topology_flags
            SET is_active = FALSE,
                updated_at = NOW()
            WHERE part_id = %s
              AND source = 'MACHINE'
              AND (qa_run_id IS NULL OR qa_run_id <> %s::uuid)
              AND is_active = TRUE
              AND (resolved = TRUE OR review_status <> 'OPEN' OR reviewed_at IS NOT NULL)
            """,
            (part_id, qa_run_id),
        )
        superseded_reviewed = cur.rowcount or 0

        cur.execute(
            """
            SELECT COUNT(*)
            FROM topology_flags
            WHERE part_id = %s
              AND (
                  source = 'MANUAL'
                  OR resolved = TRUE
                  OR review_status <> 'OPEN'
                  OR reviewed_at IS NOT NULL
              )
            """,
            (part_id,),
        )
        preserved_count = int(cur.fetchone()[0] or 0)

        # 6. Sync has_overlap (only unresolved active geometry-conflict/error flags)
        cur.execute(
            """
            UPDATE cadastral_features cf
            SET has_overlap = EXISTS (
                SELECT 1
                FROM topology_flags tf
                WHERE tf.part_id = cf.part_id
                  AND tf.resolved = FALSE
                  AND tf.is_active = TRUE
                  AND tf.flag_type IN ('OVERLAP', 'ENCROACHMENT_ROAD', 'DUPLICATE_GEOM', 'SELF_INTERSECTION', 'INVALID_GEOMETRY')
                  AND (tf.feature_a_id = cf.id OR tf.feature_b_id = cf.id)
            ),
            updated_at = NOW()
            WHERE cf.part_id = %s
            """,
            (part_id,),
        )

        # 7. Recompute routing_tier on unlocked features consistently (>= 0.85 HIGH, >= 0.60 MEDIUM)
        cur.execute(
            """
            WITH flag_summary AS (
                SELECT
                    f.id AS feature_id,
                    BOOL_OR(tf.severity = 'ERROR') AS has_error,
                    BOOL_OR(tf.severity = 'WARNING') AS has_warning
                FROM cadastral_features f
                LEFT JOIN topology_flags tf
                  ON tf.part_id = f.part_id
                 AND tf.resolved = FALSE
                 AND tf.is_active = TRUE
                 AND (tf.feature_a_id = f.id OR tf.feature_b_id = f.id)
                WHERE f.part_id = %s
                  AND f.is_locked = FALSE
                  AND f.is_superseded = FALSE
                GROUP BY f.id
            )
            UPDATE cadastral_features cf
            SET routing_tier = CASE
                WHEN COALESCE(fs.has_error, FALSE) OR cf.confidence_score < 0.60 THEN 'LOW'
                WHEN COALESCE(fs.has_warning, FALSE) OR cf.confidence_score < 0.85 THEN 'MEDIUM'
                ELSE 'HIGH'
            END,
            area_sqm = ROUND(ST_Area(cf.geom::geography)::numeric, 2),
            updated_at = NOW()
            FROM flag_summary fs
            WHERE cf.id = fs.feature_id
            """,
            (part_id,),
        )

        cur.execute(
            """
            SELECT flag_type, COUNT(*)
            FROM topology_flags
            WHERE part_id = %s
              AND resolved = FALSE
              AND is_active = TRUE
            GROUP BY flag_type
            """,
            (part_id,),
        )
        flag_counts = {row[0]: int(row[1]) for row in cur.fetchall()}

    return {
        "flag_counts": flag_counts,
        "flags_created": created_total,
        "flags_updated": updated_total,
        "flags_deleted_stale": deleted_stale,
        "flags_superseded": superseded_reviewed,
        "flags_preserved": preserved_count,
    }


def _run_qa_checks(conn: psycopg.Connection, part_id: str, qa_run_id: Optional[str] = None) -> Dict[str, int]:
    """Backward-compatible wrapper returning active unresolved flag counts by type."""
    run_id = qa_run_id or str(uuid4())
    result = _reconcile_machine_flags(conn, part_id, run_id)
    return result["flag_counts"]


@celery_app.task(
    bind=True,
    name="app.workers.tasks.topology_task.run_topology_qa",
    autoretry_for=_RETRYABLE_EXCEPTIONS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 2},
)
def run_topology_qa(self, job_id: str, part_id: str) -> dict:
    """Safely merges ROAD tile-seam fragments and runs idempotent, review-preserving PostGIS QA."""
    settings = get_settings()
    qa_run_id = str(uuid4())
    redis_client: Optional[redis.Redis] = None
    try:
        redis_client = redis.from_url(settings.redis_url, decode_responses=True)
    except Exception:
        redis_client = None

    conn = psycopg.connect(_psycopg_dsn())
    try:
        _create_qa_run(conn, qa_run_id, job_id, part_id)
        _publish_progress(
            redis_client,
            job_id,
            {
                "job_id": job_id,
                "qa_run_id": qa_run_id,
                "status": "AI_PROCESSING",
                "stage": "merging_seams_and_qa",
                "progress_pct": 92,
            },
        )

        with conn.transaction():
            seam_merged_count = _merge_road_seams_preserving_ids(conn, part_id)
            qa_stats = _reconcile_machine_flags(conn, part_id, qa_run_id)
            flag_counts = qa_stats["flag_counts"]

            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT feature_type, COUNT(*)
                    FROM cadastral_features
                    WHERE part_id = %s
                      AND is_superseded = FALSE
                    GROUP BY feature_type
                    """,
                    (part_id,),
                )
                feature_counts = {row[0]: int(row[1]) for row in cur.fetchall()}
                total_features = sum(feature_counts.values())
                total_flags = sum(flag_counts.values())

                martin_base = settings.martin_public_url.rstrip("/")
                result_patch = {
                    "qa_run_id": qa_run_id,
                    "qa_rules_version": RULES_VERSION,
                    "seam_merged_count": seam_merged_count,
                    "feature_count": total_features,
                    "feature_counts": feature_counts,
                    "topology_flag_count": total_flags,
                    "topology_flag_counts": flag_counts,
                    "flags_created": qa_stats["flags_created"],
                    "flags_updated": qa_stats["flags_updated"],
                    "flags_preserved": qa_stats["flags_preserved"],
                    "flags_superseded": qa_stats["flags_superseded"],
                    "martin_tile_url": f"{martin_base}/mvt_cadastral_features/{{z}}/{{x}}/{{y}}?part_id={part_id}",
                    "martin_flags_url": f"{martin_base}/mvt_topology_flags/{{z}}/{{x}}/{{y}}?part_id={part_id}",
                }

                cur.execute(
                    """
                    UPDATE processing_jobs
                    SET status = 'READY_FOR_REVIEW',
                        progress_percent = 100,
                        stage = 'ready_for_review',
                        result_json = COALESCE(result_json, '{}'::jsonb) || %s::jsonb,
                        completed_at = %s,
                        updated_at = NOW()
                    WHERE id = %s::uuid
                    """,
                    (json.dumps(result_patch), datetime.now(timezone.utc), job_id),
                )

        _finish_qa_run(
            conn,
            qa_run_id,
            status="completed",
            seam_merged_count=seam_merged_count,
            flags_created=qa_stats["flags_created"],
            flags_updated=qa_stats["flags_updated"],
            flags_preserved=qa_stats["flags_preserved"],
            flags_superseded=qa_stats["flags_superseded"],
            summary_json=result_patch,
        )
        _publish_progress(
            redis_client,
            job_id,
            {
                "job_id": job_id,
                "status": "READY_FOR_REVIEW",
                "stage": "ready_for_review",
                "progress_pct": 100,
                **result_patch,
            },
        )
        logger.info(
            "Stage 2.5 topology QA completed",
            extra={"job_id": job_id, "part_id": part_id, **result_patch},
        )
        return result_patch

    except Exception as exc:
        logger.exception(
            "Stage 2.5 topology QA failed",
            extra={"job_id": job_id, "part_id": part_id, "qa_run_id": qa_run_id},
        )
        conn.rollback()
        is_retryable = isinstance(exc, _RETRYABLE_EXCEPTIONS)
        current_retries = int(getattr(self.request, "retries", 0) or 0)
        max_retries = int(getattr(self, "max_retries", 0) or 0)
        will_retry = is_retryable and current_retries < max_retries

        try:
            _finish_qa_run(conn, qa_run_id, status="failed", error_message=str(exc))
        except Exception:
            conn.rollback()

        with conn.cursor() as cur:
            if will_retry:
                cur.execute(
                    """
                    UPDATE processing_jobs
                    SET status = 'retrying',
                        stage = %s,
                        error_message = %s,
                        updated_at = NOW()
                    WHERE id = %s::uuid
                    """,
                    (f"qa_retrying_attempt_{current_retries + 1}", str(exc), job_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE processing_jobs
                    SET status = 'failed',
                        stage = 'qa_failed',
                        error_message = %s,
                        updated_at = NOW()
                    WHERE id = %s::uuid
                    """,
                    (str(exc), job_id),
                )
        conn.commit()
        _publish_progress(
            redis_client,
            job_id,
            {
                "job_id": job_id,
                "qa_run_id": qa_run_id,
                "status": "retrying" if will_retry else "failed",
                "stage": f"qa_retrying_attempt_{current_retries + 1}" if will_retry else "qa_failed",
                "error": str(exc),
            },
        )
        raise
    finally:
        conn.close()
        if redis_client is not None:
            redis_client.close()
