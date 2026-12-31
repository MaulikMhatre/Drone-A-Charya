import json
import math
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.core.security import (
    AuthenticatedUser,
    ensure_part_access,
    get_current_user,
    require_editor,
)
from app.db.session import get_db
from app.schemas.feature import (
    AuditLogSchema,
    FeatureCreateRequest,
    FeatureDeleteRequest,
    FeatureDeleteResponse,
    FeatureDetailResponse,
    FeaturePatchRequest,
    FeaturePatchResponse,
    TopologyFlagSchema,
    TopologyValidateResponse,
)

router = APIRouter(prefix="/features", tags=["features"])

_ALLOWED_GEOM_TYPES = frozenset({"Polygon", "MultiPolygon"})

# Phase D-compatible QA thresholds (kept identical to topology_task.QA_CONFIG)
_PARCEL_OVERLAP_MIN_SQM = 0.5
_BUILDING_OVERLAP_MIN_SQM = 0.5
_BUILDING_ROAD_CONFLICT_MIN_SQM = 1.0
_DUPLICATE_IOU_THRESHOLD = 0.98
_SLIVER_PP_MAX = 0.05
_SLIVER_MAX_AREA_SQM = 50.0
_SMALL_PARCEL_MIN_SQM = 2.0
_SMALL_BUILDING_MIN_SQM = 1.0


def _validate_geojson_polygon_structure(geom: Dict[str, Any]) -> None:
    """Strictly validates GeoJSON Polygon/MultiPolygon type and WGS84 coordinate bounds."""
    if not isinstance(geom, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Geometry must be a GeoJSON object.",
        )

    gtype = geom.get("type")
    if gtype not in _ALLOWED_GEOM_TYPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unsupported geometry type '{gtype}'. Only Polygon and MultiPolygon are allowed.",
        )

    coords = geom.get("coordinates")
    if not isinstance(coords, list) or not coords:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Geometry coordinates must be a non-empty array.",
        )

    polygons = [coords] if gtype == "Polygon" else coords
    for poly_idx, poly in enumerate(polygons):
        if not isinstance(poly, list) or not poly:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Polygon component {poly_idx} must contain at least one linear ring.",
            )
        for ring_idx, ring in enumerate(poly):
            if not isinstance(ring, list) or len(ring) < 4:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Polygon {poly_idx} ring {ring_idx} must have at least 4 coordinate positions.",
                )
            for pt in ring:
                if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Each coordinate position must contain numeric [lon, lat].",
                    )
                lon, lat = pt[0], pt[1]
                if not (isinstance(lon, (int, float)) and isinstance(lat, (int, float))):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Coordinate values must be numeric.",
                    )
                if isinstance(lon, bool) or isinstance(lat, bool):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Coordinate values must be numeric, not boolean.",
                    )
                if not (math.isfinite(lon) and math.isfinite(lat)):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Coordinate values must be finite numbers.",
                    )
                if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Coordinate [{lon}, {lat}] is outside valid EPSG:4326 lon/lat bounds.",
                    )


def _load_flags(db: Session, feature_id: UUID) -> List[TopologyFlagSchema]:
    rows = db.execute(
        text(
            """
            SELECT id, flag_type, severity, COALESCE(overlap_area_sqm, 0)::float8,
                   CASE WHEN feature_a_id = :fid THEN feature_b_id ELSE feature_a_id END AS other_id,
                   resolved, source, review_status, rule_code, is_active, review_note, created_at
            FROM topology_flags
            WHERE resolved = FALSE
              AND is_active = TRUE
              AND (feature_a_id = :fid OR feature_b_id = :fid)
            ORDER BY
                CASE severity WHEN 'ERROR' THEN 0 WHEN 'WARNING' THEN 1 ELSE 2 END,
                created_at DESC
            """
        ),
        {"fid": feature_id},
    ).fetchall()

    return [
        TopologyFlagSchema(
            id=r[0],
            flag_type=r[1],
            severity=r[2],
            overlap_area_sqm=float(r[3]),
            feature_b_id=r[4],
            resolved=bool(r[5]),
            source=r[6],
            review_status=r[7],
            rule_code=r[8],
            is_active=bool(r[9]),
            review_note=r[10],
            created_at=r[11],
        )
        for r in rows
    ]


def _load_audit_logs(db: Session, feature_id: UUID) -> List[AuditLogSchema]:
    rows = db.execute(
        text(
            """
            SELECT id, editor_id, action, feature_version,
                   COALESCE(previous_attributes, '{}'::jsonb),
                   COALESCE(new_attributes, '{}'::jsonb),
                   reason, created_at
            FROM parcel_audit_logs
            WHERE feature_id = :fid
            ORDER BY created_at DESC
            LIMIT 50
            """
        ),
        {"fid": feature_id},
    ).fetchall()
    return [
        AuditLogSchema(
            id=r[0],
            editor_id=r[1],
            action=r[2],
            feature_version=r[3],
            previous_attributes=dict(r[4] or {}),
            new_attributes=dict(r[5] or {}),
            reason=r[6],
            created_at=r[7],
        )
        for r in rows
    ]


def _reconcile_feature_flags(db: Session, part_id: str, feature_id: UUID) -> None:
    """Incrementally reconciles Phase D-compatible MACHINE flags for one edited feature.

    Guarantees:
    - Never flags normal BUILDING-in-PARCEL, ROAD-crossing-PARCEL, or ST_Touches boundaries.
    - Never deletes or overwrites MANUAL, reviewed, or resolved topology flags.
    - Marks stale reviewed/resolved MACHINE flags as is_active = FALSE instead of deleting.
    - Syncs has_overlap and routing_tier on affected unlocked features.
    """
    touched_fps: List[str] = []

    def _upsert_and_track(query_sql: str, params: Dict[str, Any]) -> None:
        rows = db.execute(
            text(
                f"""
                WITH candidates AS (
                    {query_sql}
                )
                INSERT INTO topology_flags (
                    part_id, feature_a_id, feature_b_id, flag_type, severity,
                    overlap_area_sqm, flag_geom, resolved, source, review_status,
                    rule_code, flag_fingerprint, is_active, details_json, updated_at
                )
                SELECT
                    c.part_id, c.feature_a_id, c.feature_b_id, c.flag_type, c.severity,
                    c.overlap_area_sqm, c.flag_geom, FALSE, 'MACHINE', 'OPEN',
                    c.rule_code, c.flag_fingerprint, TRUE, c.details_json, NOW()
                FROM candidates c
                ON CONFLICT (flag_fingerprint)
                    WHERE source = 'MACHINE' AND flag_fingerprint IS NOT NULL
                DO UPDATE SET
                    severity = EXCLUDED.severity,
                    overlap_area_sqm = EXCLUDED.overlap_area_sqm,
                    flag_geom = EXCLUDED.flag_geom,
                    rule_code = EXCLUDED.rule_code,
                    is_active = TRUE,
                    details_json = EXCLUDED.details_json,
                    updated_at = NOW()
                RETURNING flag_fingerprint
                """
            ),
            params,
        ).fetchall()
        touched_fps.extend(r[0] for r in rows if r[0])

    # 1. Sliver candidate (PARCEL / BUILDING only — excludes linear ROAD/WATER)
    _upsert_and_track(
        """
        SELECT
            m.part_id, m.id AS feature_a_id, NULL::uuid AS feature_b_id,
            'SLIVER' AS flag_type, 'WARNING' AS severity,
            ROUND(m.area_m2::numeric, 2) AS overlap_area_sqm,
            m.geom AS flag_geom, 'QA_SLIVER_CANDIDATE' AS rule_code,
            md5(m.part_id || '|SLIVER|' || m.id::text || '|') AS flag_fingerprint,
            jsonb_build_object(
                'feature_type', m.feature_type,
                'polsby_popper', ROUND(m.pp::numeric, 4),
                'area_sqm', ROUND(m.area_m2::numeric, 2)
            ) AS details_json
        FROM (
            SELECT
                cf.part_id, cf.id, cf.feature_type, cf.geom,
                ST_Area(cf.geom::geography) AS area_m2,
                (4.0 * PI() * ST_Area(cf.geom::geography))
                    / NULLIF(POWER(ST_Perimeter(cf.geom::geography), 2), 0) AS pp
            FROM cadastral_features cf
            WHERE cf.id = :fid
              AND cf.feature_type IN ('PARCEL', 'BUILDING')
              AND ST_IsValid(cf.geom)
        ) m
        WHERE m.area_m2 > 0 AND m.area_m2 < :sliver_max_area AND m.pp < :sliver_pp
        """,
        {"fid": feature_id, "sliver_max_area": _SLIVER_MAX_AREA_SQM, "sliver_pp": _SLIVER_PP_MAX},
    )

    # 2. Small fragment candidate
    _upsert_and_track(
        """
        SELECT
            m.part_id, m.id AS feature_a_id, NULL::uuid AS feature_b_id,
            'SMALL_FRAGMENT' AS flag_type, 'WARNING' AS severity,
            ROUND(m.area_m2::numeric, 2) AS overlap_area_sqm,
            m.geom AS flag_geom, 'QA_SMALL_FRAGMENT' AS rule_code,
            md5(m.part_id || '|SMALL_FRAGMENT|' || m.id::text || '|') AS flag_fingerprint,
            jsonb_build_object(
                'feature_type', m.feature_type,
                'area_sqm', ROUND(m.area_m2::numeric, 2)
            ) AS details_json
        FROM (
            SELECT cf.part_id, cf.id, cf.feature_type, cf.geom, ST_Area(cf.geom::geography) AS area_m2
            FROM cadastral_features cf
            WHERE cf.id = :fid
              AND cf.feature_type IN ('PARCEL', 'BUILDING')
              AND ST_IsValid(cf.geom)
        ) m
        WHERE (m.feature_type = 'PARCEL' AND m.area_m2 < :small_parcel)
           OR (m.feature_type = 'BUILDING' AND m.area_m2 < :small_bldg)
        """,
        {"fid": feature_id, "small_parcel": _SMALL_PARCEL_MIN_SQM, "small_bldg": _SMALL_BUILDING_MIN_SQM},
    )

    # 3. Pairwise Phase D-compatible checks against bbox neighbors
    _upsert_and_track(
        """
        WITH edited AS (
            SELECT id, part_id, feature_type, geom, ST_Area(geom::geography) AS area_e
            FROM cadastral_features
            WHERE id = :fid AND ST_IsValid(geom)
        ),
        pairs AS (
            SELECT
                e.part_id,
                LEAST(e.id, b.id) AS feature_a_id,
                GREATEST(e.id, b.id) AS feature_b_id,
                CASE WHEN e.id < b.id THEN e.feature_type ELSE b.feature_type END AS type_a,
                CASE WHEN e.id < b.id THEN b.feature_type ELSE e.feature_type END AS type_b,
                ST_CollectionExtract(ST_Intersection(e.geom, b.geom), 3) AS inter_geom,
                e.area_e AS area_a,
                ST_Area(b.geom::geography) AS area_b
            FROM edited e
            JOIN cadastral_features b
              ON b.part_id = e.part_id
             AND b.id <> e.id
             AND b.geom && e.geom
             AND ST_Intersects(e.geom, b.geom)
             AND NOT ST_Touches(e.geom, b.geom)
            WHERE ST_IsValid(b.geom)
              AND b.is_superseded = FALSE
              AND (
                  (e.feature_type = 'PARCEL' AND b.feature_type = 'PARCEL')
                  OR (e.feature_type = 'BUILDING' AND b.feature_type = 'BUILDING')
                  OR (e.feature_type = 'BUILDING' AND b.feature_type = 'ROAD')
                  OR (e.feature_type = 'ROAD' AND b.feature_type = 'BUILDING')
              )
        ),
        measured AS (
            SELECT
                part_id, feature_a_id, feature_b_id, type_a, type_b, inter_geom,
                ST_Area(inter_geom::geography) AS inter_area,
                ST_Area(inter_geom::geography)
                    / NULLIF(GREATEST(area_a + area_b - ST_Area(inter_geom::geography), 0.0001), 0) AS iou
            FROM pairs
            WHERE inter_geom IS NOT NULL AND NOT ST_IsEmpty(inter_geom)
        ),
        classified AS (
            SELECT
                part_id, feature_a_id, feature_b_id, inter_area, inter_geom, iou, type_a, type_b,
                CASE
                    WHEN type_a = type_b AND iou >= :dup_iou THEN 'DUPLICATE_GEOM'
                    WHEN type_a = 'PARCEL' AND type_b = 'PARCEL' AND inter_area > :parcel_ov THEN 'OVERLAP'
                    WHEN type_a = 'BUILDING' AND type_b = 'BUILDING' AND inter_area > :bldg_ov THEN 'OVERLAP'
                    WHEN ((type_a = 'BUILDING' AND type_b = 'ROAD') OR (type_a = 'ROAD' AND type_b = 'BUILDING'))
                         AND inter_area > :road_ov THEN 'ENCROACHMENT_ROAD'
                    ELSE NULL
                END AS flag_type,
                CASE
                    WHEN type_a = type_b AND iou >= :dup_iou THEN 'ERROR'
                    WHEN type_a = 'PARCEL' AND type_b = 'PARCEL' AND inter_area > :parcel_ov THEN 'ERROR'
                    WHEN type_a = 'BUILDING' AND type_b = 'BUILDING' AND inter_area > :bldg_ov THEN 'WARNING'
                    WHEN ((type_a = 'BUILDING' AND type_b = 'ROAD') OR (type_a = 'ROAD' AND type_b = 'BUILDING'))
                         AND inter_area > :road_ov THEN 'WARNING'
                    ELSE NULL
                END AS severity,
                CASE
                    WHEN type_a = type_b AND iou >= :dup_iou THEN 'QA_DUPLICATE_GEOM'
                    WHEN type_a = 'PARCEL' AND type_b = 'PARCEL' AND inter_area > :parcel_ov THEN 'QA_PARCEL_OVERLAP'
                    WHEN type_a = 'BUILDING' AND type_b = 'BUILDING' AND inter_area > :bldg_ov THEN 'QA_BUILDING_OVERLAP'
                    WHEN ((type_a = 'BUILDING' AND type_b = 'ROAD') OR (type_a = 'ROAD' AND type_b = 'BUILDING'))
                         AND inter_area > :road_ov THEN 'QA_BUILDING_ROAD_CONFLICT'
                    ELSE NULL
                END AS rule_code
            FROM measured
        )
        SELECT
            part_id, feature_a_id, feature_b_id, flag_type, severity,
            ROUND(inter_area::numeric, 2) AS overlap_area_sqm,
            inter_geom AS flag_geom, rule_code,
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
        {
            "fid": feature_id,
            "dup_iou": _DUPLICATE_IOU_THRESHOLD,
            "parcel_ov": _PARCEL_OVERLAP_MIN_SQM,
            "bldg_ov": _BUILDING_OVERLAP_MIN_SQM,
            "road_ov": _BUILDING_ROAD_CONFLICT_MIN_SQM,
        },
    )

    # 4. Reconcile stale MACHINE flags touching this feature WITHOUT touching MANUAL/reviewed/resolved flags
    if touched_fps:
        db.execute(
            text(
                """
                DELETE FROM topology_flags
                WHERE part_id = :part_id
                  AND source = 'MACHINE'
                  AND (feature_a_id = :fid OR feature_b_id = :fid)
                  AND NOT (flag_fingerprint = ANY(:touched_fps))
                  AND resolved = FALSE
                  AND review_status = 'OPEN'
                  AND reviewed_at IS NULL
                """
            ),
            {"part_id": part_id, "fid": feature_id, "touched_fps": touched_fps},
        )
        db.execute(
            text(
                """
                UPDATE topology_flags
                SET is_active = FALSE, updated_at = NOW()
                WHERE part_id = :part_id
                  AND source = 'MACHINE'
                  AND (feature_a_id = :fid OR feature_b_id = :fid)
                  AND NOT (flag_fingerprint = ANY(:touched_fps))
                  AND is_active = TRUE
                  AND (resolved = TRUE OR review_status <> 'OPEN' OR reviewed_at IS NOT NULL)
                """
            ),
            {"part_id": part_id, "fid": feature_id, "touched_fps": touched_fps},
        )
    else:
        db.execute(
            text(
                """
                DELETE FROM topology_flags
                WHERE part_id = :part_id
                  AND source = 'MACHINE'
                  AND (feature_a_id = :fid OR feature_b_id = :fid)
                  AND resolved = FALSE
                  AND review_status = 'OPEN'
                  AND reviewed_at IS NULL
                """
            ),
            {"part_id": part_id, "fid": feature_id},
        )
        db.execute(
            text(
                """
                UPDATE topology_flags
                SET is_active = FALSE, updated_at = NOW()
                WHERE part_id = :part_id
                  AND source = 'MACHINE'
                  AND (feature_a_id = :fid OR feature_b_id = :fid)
                  AND is_active = TRUE
                  AND (resolved = TRUE OR review_status <> 'OPEN' OR reviewed_at IS NOT NULL)
                """
            ),
            {"part_id": part_id, "fid": feature_id},
        )

    # 5. Sync has_overlap and routing_tier for edited feature + bbox neighbors
    affected_rows = db.execute(
        text(
            """
            SELECT b.id
            FROM cadastral_features a
            JOIN cadastral_features b
              ON b.part_id = a.part_id
             AND b.is_superseded = FALSE
             AND (b.id = a.id OR b.geom && a.geom)
            WHERE a.id = :fid
            """
        ),
        {"fid": feature_id},
    ).fetchall()
    _sync_overlap_and_routing(db, part_id, [r[0] for r in affected_rows])


def _sync_overlap_and_routing(db: Session, part_id: str, target_ids: List[UUID]) -> None:
    if not target_ids:
        return
    db.execute(
        text(
            """
            WITH flag_summary AS (
                SELECT
                    f.id AS feature_id,
                    BOOL_OR(
                        tf.flag_type IN ('OVERLAP', 'ENCROACHMENT_ROAD', 'DUPLICATE_GEOM', 'SELF_INTERSECTION', 'INVALID_GEOMETRY')
                    ) AS has_conflict,
                    BOOL_OR(tf.severity = 'ERROR') AS has_error,
                    BOOL_OR(tf.severity = 'WARNING') AS has_warning
                FROM cadastral_features f
                LEFT JOIN topology_flags tf
                  ON tf.part_id = f.part_id
                 AND tf.resolved = FALSE
                 AND tf.is_active = TRUE
                 AND (tf.feature_a_id = f.id OR tf.feature_b_id = f.id)
                WHERE f.part_id = :part_id
                  AND f.id = ANY(:ids)
                GROUP BY f.id
            )
            UPDATE cadastral_features cf
            SET has_overlap = COALESCE(fs.has_conflict, FALSE),
                routing_tier = CASE
                    WHEN cf.is_locked THEN cf.routing_tier
                    WHEN COALESCE(fs.has_error, FALSE) OR cf.confidence_score < 0.60 THEN 'LOW'
                    WHEN COALESCE(fs.has_warning, FALSE) OR cf.confidence_score < 0.85 THEN 'MEDIUM'
                    ELSE 'HIGH'
                END,
                updated_at = NOW()
            FROM flag_summary fs
            WHERE cf.id = fs.feature_id
            """
        ),
        {"part_id": part_id, "ids": target_ids},
    )


@router.post("", response_model=FeatureDetailResponse, status_code=status.HTTP_201_CREATED)
def create_feature(
    payload: FeatureCreateRequest,
    user: AuthenticatedUser = Depends(require_editor),
    db: Session = Depends(get_db),
) -> FeatureDetailResponse:
    """Creates a new user-drawn Polygon/MultiPolygon in PostGIS with append-only audit history."""
    ensure_part_access(user, payload.part_id)
    _validate_geojson_polygon_structure(payload.geometry)

    gjson_str = json.dumps(payload.geometry)
    validity = db.execute(
        text(
            """
            WITH candidate AS (
                SELECT ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(:gjson), 4326)) AS g
            )
            SELECT GeometryType(g), ST_IsValid(g), ST_IsValidReason(g), ST_IsEmpty(g)
            FROM candidate
            """
        ),
        {"gjson": gjson_str},
    ).fetchone()
    if not validity or validity[3] or validity[0] != "MULTIPOLYGON" or not validity[1]:
        reason = validity[2] if validity else "Invalid GeoJSON geometry"
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid geometry: {reason}",
        )

    owner_val = (payload.owner_name or "").strip() or "Unassigned"
    survey_val = (payload.survey_no or "").strip() or None

    # Link to most recent job for this part if it exists (optional FK)
    job_row = db.execute(
        text(
            """
            SELECT id FROM processing_jobs
            WHERE asset_id::text = :part_id
            ORDER BY updated_at DESC
            LIMIT 1
            """
        ),
        {"part_id": payload.part_id},
    ).fetchone()
    job_id_val = job_row[0] if job_row else None

    created = db.execute(
        text(
            """
            WITH new_g AS (
                SELECT ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(:gjson), 4326)) AS g
            )
            INSERT INTO cadastral_features (
                part_id, job_id, feature_type, stage, geom,
                owner_name, survey_no, area_sqm, confidence_score,
                routing_tier, has_overlap, is_locked, version
            )
            SELECT
                :part_id, :job_id, :feature_type, 'MAP_2_GT', new_g.g,
                :owner_name, :survey_no,
                ROUND(ST_Area(new_g.g::geography)::numeric, 2),
                1.0, 'HIGH', FALSE, FALSE, 1
            FROM new_g
            RETURNING id, geom
            """
        ),
        {
            "part_id": payload.part_id,
            "job_id": job_id_val,
            "feature_type": payload.feature_type,
            "gjson": gjson_str,
            "owner_name": owner_val,
            "survey_no": survey_val,
        },
    ).fetchone()
    feature_id = created[0]

    new_attrs = {
        "event": "CREATE",
        "feature_type": payload.feature_type,
        "owner_name": owner_val,
        "survey_no": survey_val,
        "stage": "MAP_2_GT",
    }
    db.execute(
        text(
            """
            INSERT INTO parcel_audit_logs (
                feature_id, part_id, feature_version, editor_id, action,
                previous_geom, new_geom, previous_attributes, new_attributes, reason
            )
            VALUES (
                :fid, :part_id, 1, :editor_id, 'VERTEX_EDIT',
                NULL, :new_geom, '{}'::jsonb, CAST(:new_attrs AS jsonb), :reason
            )
            """
        ),
        {
            "fid": feature_id,
            "part_id": payload.part_id,
            "editor_id": user.user_id,
            "new_geom": created[1],
            "new_attrs": json.dumps(new_attrs),
            "reason": payload.reason or "User-drawn feature in Editing Studio",
        },
    )

    _reconcile_feature_flags(db, payload.part_id, feature_id)
    db.commit()
    return get_feature(feature_id=feature_id, include_neighbors=False, user=user, db=db)


@router.post("/parts/{part_id}/validate-topology", response_model=TopologyValidateResponse)
def validate_part_topology(
    part_id: str,
    user: AuthenticatedUser = Depends(require_editor),
    db: Session = Depends(get_db),
) -> TopologyValidateResponse:
    """Queues Stage 2.5 PostGIS topology QA on cpu_geo and returns active flag summary."""
    ensure_part_access(user, part_id)

    job_row = db.execute(
        text(
            """
            SELECT id::text FROM processing_jobs
            WHERE asset_id::text = :part_id
            ORDER BY updated_at DESC
            LIMIT 1
            """
        ),
        {"part_id": part_id},
    ).fetchone()
    job_id_str = job_row[0] if job_row else None

    flag_rows = db.execute(
        text(
            """
            SELECT flag_type, COUNT(*)::int
            FROM topology_flags
            WHERE part_id = :part_id AND resolved = FALSE AND is_active = TRUE
            GROUP BY flag_type
            """
        ),
        {"part_id": part_id},
    ).fetchall()
    flag_counts = {r[0]: int(r[1]) for r in flag_rows}
    total_flags = sum(flag_counts.values())

    from app.workers.celery_app import celery_app

    queued = False
    task_id = None
    msg = "Active PostGIS topology flags retrieved."
    try:
        async_res = celery_app.send_task(
            "app.workers.tasks.topology_task.run_topology_qa",
            kwargs={"job_id": job_id_str, "part_id": part_id},
            queue="cpu_geo",
            ignore_result=True,
        )
        queued = True
        task_id = str(async_res.id) if async_res and async_res.id else None
        msg = "Topology QA queued on PostGIS cpu_geo worker."
    except Exception as exc:
        msg = f"Could not enqueue full QA task ({exc}); showing current active flags."

    return TopologyValidateResponse(
        part_id=part_id,
        job_id=job_id_str,
        queued=queued,
        task_id=task_id,
        active_flag_count=total_flags,
        active_flag_counts=flag_counts,
        message=msg,
    )


@router.get("/search")
def search_features(
    part_id: str = Query(..., min_length=1, max_length=128),
    q: Optional[str] = Query(default=None, max_length=128),
    feature_type: Optional[str] = Query(default=None, max_length=32),
    limit: int = Query(default=30, ge=1, le=100),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Lightweight metadata-only feature search for Studio (never returns full geometry arrays)."""
    ensure_part_access(user, part_id)
    clauses = ["cf.part_id = :part_id", "cf.is_superseded = FALSE"]
    params: Dict[str, Any] = {"part_id": part_id, "limit": limit}
    if feature_type and feature_type.upper() in {"PARCEL", "BUILDING", "ROAD", "WATER"}:
        clauses.append("cf.feature_type = :ftype")
        params["ftype"] = feature_type.upper()
    if q and q.strip():
        params["q_like"] = f"%{q.strip()}%"
        clauses.append(
            "(cf.id::text ILIKE :q_like OR COALESCE(cf.survey_no, '') ILIKE :q_like "
            "OR COALESCE(cf.owner_name, '') ILIKE :q_like OR COALESCE(cf.ulpin, '') ILIKE :q_like "
            "OR cf.feature_type ILIKE :q_like OR cf.stage ILIKE :q_like)"
        )

    where_sql = " AND ".join(clauses)
    rows = db.execute(
        text(
            f"""
            SELECT
                cf.id::text, cf.feature_type, cf.stage,
                COALESCE(cf.area_sqm, 0)::float8 AS area_sqm,
                COALESCE(cf.confidence_score, 0)::float8 AS confidence_score,
                cf.routing_tier, cf.version, cf.survey_no, cf.owner_name,
                ST_XMin(ST_Transform(cf.geom, 4326))::float8 AS min_lng,
                ST_YMin(ST_Transform(cf.geom, 4326))::float8 AS min_lat,
                ST_XMax(ST_Transform(cf.geom, 4326))::float8 AS max_lng,
                ST_YMax(ST_Transform(cf.geom, 4326))::float8 AS max_lat,
                EXISTS (
                    SELECT 1 FROM topology_flags tf
                    WHERE tf.is_active = TRUE AND (tf.feature_a_id = cf.id OR tf.feature_b_id = cf.id)
                ) AS has_active_flag
            FROM cadastral_features cf
            WHERE {where_sql}
            ORDER BY has_active_flag DESC, cf.area_sqm DESC NULLS LAST, cf.id
            LIMIT :limit
            """
        ),
        params,
    ).fetchall()

    return {
        "part_id": part_id,
        "count": len(rows),
        "items": [
            {
                "id": r[0],
                "feature_type": r[1],
                "stage": r[2],
                "area_sqm": round(float(r[3] or 0), 2),
                "confidence_score": float(r[4] or 0),
                "routing_tier": r[5],
                "version": int(r[6] or 1),
                "survey_no": r[7],
                "owner_name": r[8],
                "bounds_wgs84": [r[9], r[10], r[11], r[12]] if r[9] is not None else None,
                "has_active_flag": bool(r[13]),
            }
            for r in rows
        ],
    }


@router.get("/{feature_id}/context")
def get_feature_context(
    feature_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Resolves a feature UUID to its owning part_id, processing job_id, and WGS84 bounds."""
    row = db.execute(
        text(
            """
            SELECT
                cf.id::text, cf.part_id, cf.feature_type, cf.is_superseded,
                pj.id::text AS job_id,
                ST_XMin(ST_Transform(cf.geom, 4326))::float8,
                ST_YMin(ST_Transform(cf.geom, 4326))::float8,
                ST_XMax(ST_Transform(cf.geom, 4326))::float8,
                ST_YMax(ST_Transform(cf.geom, 4326))::float8
            FROM cadastral_features cf
            LEFT JOIN LATERAL (
                SELECT id FROM processing_jobs
                WHERE asset_id::text = cf.part_id
                ORDER BY updated_at DESC
                LIMIT 1
            ) pj ON TRUE
            WHERE cf.id = :fid
            """
        ),
        {"fid": str(feature_id)},
    ).fetchone()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Feature {feature_id} not found.")
    ensure_part_access(user, row[1])
    if row[3]:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Feature {feature_id} has been deleted or superseded.",
        )
    return {
        "feature_id": row[0],
        "part_id": row[1],
        "feature_type": row[2],
        "job_id": row[4],
        "bounds_wgs84": [row[5], row[6], row[7], row[8]] if row[5] is not None else None,
    }


@router.get("/{feature_id}", response_model=FeatureDetailResponse)
def get_feature(
    feature_id: UUID,
    include_neighbors: bool = Query(default=False),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FeatureDetailResponse:
    row = db.execute(
        text(
            """
            SELECT
                id, part_id, feature_type, stage, owner_name, survey_no, ulpin,
                COALESCE(area_sqm, 0)::float8 AS area_sqm,
                COALESCE(confidence_score, 0)::float8 AS confidence_score,
                routing_tier, has_overlap, is_locked, version,
                ST_AsGeoJSON(geom)::json AS geometry_json,
                updated_at
            FROM cadastral_features
            WHERE id = :fid
            """
        ),
        {"fid": feature_id},
    ).fetchone()

    if not row:
        raise NotFoundError(f"Feature {feature_id} not found.")

    ensure_part_access(user, row[1])

    flags = _load_flags(db, feature_id)
    audit_logs = _load_audit_logs(db, feature_id)

    neighbors: List[Dict[str, Any]] = []
    if include_neighbors:
        neighbor_rows = db.execute(
            text(
                """
                SELECT
                    b.id::text, b.feature_type,
                    ST_AsGeoJSON(b.geom)::json AS geometry_json
                FROM cadastral_features a
                JOIN cadastral_features b
                  ON a.part_id = b.part_id
                 AND b.id <> a.id
                 AND ST_DWithin(a.geom::geography, b.geom::geography, 20.0)
                WHERE a.id = :fid
                LIMIT 50
                """
            ),
            {"fid": feature_id},
        ).fetchall()
        neighbors = [
            {
                "type": "Feature",
                "id": nr[0],
                "geometry": nr[2],
                "properties": {"id": nr[0], "feature_type": nr[1]},
            }
            for nr in neighbor_rows
        ]

    return FeatureDetailResponse(
        type="Feature",
        id=row[0],
        geometry=row[13],
        properties={
            "id": str(row[0]),
            "part_id": row[1],
            "feature_type": row[2],
            "stage": row[3],
            "owner_name": row[4],
            "survey_no": row[5],
            "ulpin": row[6],
            "area_sqm": float(row[7]),
            "confidence_score": float(row[8]),
            "routing_tier": row[9],
            "has_overlap": bool(row[10]),
            "is_locked": bool(row[11]),
            "version": int(row[12]),
            "updated_at": row[14].isoformat() if row[14] else None,
        },
        topology_flags=flags,
        audit_logs=audit_logs,
        neighbors=neighbors,
    )


@router.patch("/{feature_id}", response_model=FeaturePatchResponse)
def patch_feature(
    feature_id: UUID,
    payload: FeaturePatchRequest,
    user: AuthenticatedUser = Depends(require_editor),
    db: Session = Depends(get_db),
) -> FeaturePatchResponse:
    existing = db.execute(
        text(
            """
            SELECT id, part_id, feature_type, owner_name, survey_no, stage,
                   COALESCE(confidence_score, 0)::float8, is_locked, version, geom
            FROM cadastral_features
            WHERE id = :fid
            FOR UPDATE
            """
        ),
        {"fid": feature_id},
    ).fetchone()

    if not existing:
        raise NotFoundError(f"Feature {feature_id} not found.")

    part_id = existing[1]
    ensure_part_access(user, part_id)

    if bool(existing[7]):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This feature is locked and cannot be edited.",
        )

    current_version = int(existing[8])
    if current_version != payload.expected_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Version conflict: expected version {payload.expected_version}, "
                f"current server version is {current_version}. Reload the feature before saving."
            ),
        )

    geom_changed = False
    gjson_str: str | None = None
    if payload.geometry is not None:
        _validate_geojson_polygon_structure(payload.geometry)
        gjson_str = json.dumps(payload.geometry)
        validity = db.execute(
            text(
                """
                WITH candidate AS (
                    SELECT ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(:gjson), 4326)) AS g
                )
                SELECT
                    GeometryType(c.g),
                    ST_IsValid(c.g),
                    ST_IsValidReason(c.g),
                    ST_IsEmpty(c.g),
                    ST_Equals(c.g, cf.geom)
                FROM candidate c
                JOIN cadastral_features cf ON cf.id = :fid
                """
            ),
            {"gjson": gjson_str, "fid": feature_id},
        ).fetchone()

        if not validity or validity[3] or validity[0] != "MULTIPOLYGON" or not validity[1]:
            reason = validity[2] if validity else "Invalid GeoJSON geometry"
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid geometry: {reason}",
            )
        geom_changed = not bool(validity[4])

    prev_attrs = {
        "feature_type": existing[2],
        "owner_name": existing[3],
        "survey_no": existing[4],
        "stage": existing[5],
    }
    new_owner = payload.owner_name if payload.owner_name is not None else existing[3]
    new_survey = payload.survey_no if payload.survey_no is not None else existing[4]
    new_type = payload.feature_type if payload.feature_type is not None else existing[2]
    new_attrs = {
        "feature_type": new_type,
        "owner_name": new_owner,
        "survey_no": new_survey,
        "stage": "MAP_2_GT",
    }

    action = "VERTEX_EDIT" if geom_changed else "METADATA_UPDATE"
    new_version = current_version + 1

    # Optimistic concurrency UPDATE inside single atomic transaction
    if geom_changed and gjson_str is not None:
        updated_ver = db.execute(
            text(
                """
                WITH new_g AS (
                    SELECT ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(:gjson), 4326)) AS g
                )
                UPDATE cadastral_features cf
                SET geom = new_g.g,
                    area_sqm = ROUND(ST_Area(new_g.g::geography)::numeric, 2),
                    owner_name = :owner_name,
                    survey_no = :survey_no,
                    feature_type = :feature_type,
                    stage = 'MAP_2_GT',
                    version = cf.version + 1,
                    updated_at = NOW()
                FROM new_g
                WHERE cf.id = :fid AND cf.version = :expected_version
                RETURNING cf.version
                """
            ),
            {
                "fid": feature_id,
                "expected_version": payload.expected_version,
                "gjson": gjson_str,
                "owner_name": new_owner,
                "survey_no": new_survey,
                "feature_type": new_type,
            },
        ).fetchone()
    else:
        updated_ver = db.execute(
            text(
                """
                UPDATE cadastral_features
                SET owner_name = :owner_name,
                    survey_no = :survey_no,
                    feature_type = :feature_type,
                    stage = 'MAP_2_GT',
                    version = version + 1,
                    updated_at = NOW()
                WHERE id = :fid AND version = :expected_version
                RETURNING version
                """
            ),
            {
                "fid": feature_id,
                "expected_version": payload.expected_version,
                "owner_name": new_owner,
                "survey_no": new_survey,
                "feature_type": new_type,
            },
        ).fetchone()

    if not updated_ver:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Concurrent modification detected. Reload the feature before saving.",
        )

    new_version = int(updated_ver[0])

    # Server-verified user.user_id ONLY — client cannot supply editor_id
    if geom_changed and gjson_str is not None:
        audit_row = db.execute(
            text(
                """
                INSERT INTO parcel_audit_logs (
                    feature_id, part_id, feature_version, editor_id, action,
                    previous_geom, new_geom, previous_attributes, new_attributes, reason
                )
                VALUES (
                    :fid, :part_id, :feature_version, :editor_id, :action,
                    :prev_geom,
                    ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(:gjson), 4326)),
                    CAST(:prev_attrs AS jsonb),
                    CAST(:new_attrs AS jsonb),
                    :reason
                )
                RETURNING id
                """
            ),
            {
                "fid": feature_id,
                "part_id": part_id,
                "feature_version": new_version,
                "editor_id": user.user_id,
                "action": action,
                "prev_geom": existing[9],
                "gjson": gjson_str,
                "prev_attrs": json.dumps(prev_attrs),
                "new_attrs": json.dumps(new_attrs),
                "reason": payload.reason,
            },
        ).fetchone()
    else:
        audit_row = db.execute(
            text(
                """
                INSERT INTO parcel_audit_logs (
                    feature_id, part_id, feature_version, editor_id, action,
                    previous_geom, new_geom, previous_attributes, new_attributes, reason
                )
                VALUES (
                    :fid, :part_id, :feature_version, :editor_id, :action,
                    :prev_geom,
                    :prev_geom,
                    CAST(:prev_attrs AS jsonb),
                    CAST(:new_attrs AS jsonb),
                    :reason
                )
                RETURNING id
                """
            ),
            {
                "fid": feature_id,
                "part_id": part_id,
                "feature_version": new_version,
                "editor_id": user.user_id,
                "action": action,
                "prev_geom": existing[9],
                "prev_attrs": json.dumps(prev_attrs),
                "new_attrs": json.dumps(new_attrs),
                "reason": payload.reason,
            },
        ).fetchone()

    _reconcile_feature_flags(db, part_id, feature_id)
    db.commit()

    updated = db.execute(
        text(
            """
            SELECT
                id, part_id, feature_type, stage, owner_name, survey_no, ulpin,
                COALESCE(area_sqm, 0)::float8, COALESCE(confidence_score, 0)::float8,
                routing_tier, has_overlap, is_locked, version,
                ST_AsGeoJSON(geom)::json, updated_at
            FROM cadastral_features
            WHERE id = :fid
            """
        ),
        {"fid": feature_id},
    ).fetchone()

    flags = _load_flags(db, feature_id)

    return FeaturePatchResponse(
        id=updated[0],
        part_id=updated[1],
        geometry=updated[13],
        properties={
            "id": str(updated[0]),
            "part_id": updated[1],
            "feature_type": updated[2],
            "stage": updated[3],
            "owner_name": updated[4],
            "survey_no": updated[5],
            "ulpin": updated[6],
            "area_sqm": float(updated[7]),
            "confidence_score": float(updated[8]),
            "routing_tier": updated[9],
            "has_overlap": bool(updated[10]),
            "is_locked": bool(updated[11]),
            "version": int(updated[12]),
            "updated_at": updated[14].isoformat() if updated[14] else None,
        },
        overlap_flag_count=len(flags),
        topology_flags=flags,
        audit_log_id=audit_row[0],
    )


@router.delete("/{feature_id}", response_model=FeatureDeleteResponse)
def delete_feature(
    feature_id: UUID,
    payload: FeatureDeleteRequest,
    user: AuthenticatedUser = Depends(require_editor),
    db: Session = Depends(get_db),
) -> FeatureDeleteResponse:
    existing = db.execute(
        text(
            """
            SELECT id, part_id, feature_type, owner_name, survey_no, stage, is_locked, version, geom
            FROM cadastral_features
            WHERE id = :fid
            FOR UPDATE
            """
        ),
        {"fid": feature_id},
    ).fetchone()

    if not existing:
        raise NotFoundError(f"Feature {feature_id} not found.")

    part_id = existing[1]
    ensure_part_access(user, part_id)

    if bool(existing[6]):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This feature is locked and cannot be deleted.",
        )

    current_version = int(existing[7])
    if current_version != payload.expected_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Version conflict: expected version {payload.expected_version}, "
                f"current server version is {current_version}."
            ),
        )

    # Identify bbox neighbors BEFORE delete so overlap/routing state stays accurate
    neighbor_rows = db.execute(
        text(
            """
            SELECT b.id
            FROM cadastral_features a
            JOIN cadastral_features b
              ON b.part_id = a.part_id AND b.id <> a.id AND b.geom && a.geom
            WHERE a.id = :fid
            """
        ),
        {"fid": feature_id},
    ).fetchall()
    neighbor_ids = [r[0] for r in neighbor_rows]

    prev_attrs = {
        "feature_type": existing[2],
        "owner_name": existing[3],
        "survey_no": existing[4],
        "stage": existing[5],
    }

    # Append-only DELETE audit snapshot (SURVIVES feature deletion — no ON DELETE CASCADE!)
    audit_row = db.execute(
        text(
            """
            INSERT INTO parcel_audit_logs (
                feature_id, part_id, feature_version, editor_id, action,
                previous_geom, new_geom, previous_attributes, new_attributes, reason
            )
            VALUES (
                :fid, :part_id, :feature_version, :editor_id, 'DELETE',
                :prev_geom, NULL, CAST(:prev_attrs AS jsonb), '{}'::jsonb, :reason
            )
            RETURNING id
            """
        ),
        {
            "fid": feature_id,
            "part_id": part_id,
            "feature_version": current_version,
            "editor_id": user.user_id,
            "prev_geom": existing[8],
            "prev_attrs": json.dumps(prev_attrs),
            "reason": payload.reason,
        },
    ).fetchone()

    deleted = db.execute(
        text("DELETE FROM cadastral_features WHERE id = :fid AND version = :expected_version RETURNING id"),
        {"fid": feature_id, "expected_version": payload.expected_version},
    ).fetchone()
    if not deleted:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Concurrent modification detected. Reload before deleting.",
        )

    _sync_overlap_and_routing(db, part_id, neighbor_ids)
    db.commit()

    return FeatureDeleteResponse(
        id=feature_id,
        part_id=part_id,
        deleted=True,
        audit_log_id=audit_row[0],
    )
