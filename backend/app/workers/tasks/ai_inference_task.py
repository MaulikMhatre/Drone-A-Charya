from datetime import datetime, timezone
import json
import logging
import os
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse
from uuid import uuid4

import numpy as np
import psycopg
import rasterio
import redis
from rasterio.session import AWSSession
from rasterio.windows import Window

from app.core.config import get_settings
from app.workers.celery_app import celery_app
from app.workers.ml.inference_utils import (
    PreprocessingConfig,
    ProbabilityStitcher,
    build_blend_weights,
    cast_tile_for_model,
    datasets_share_grid,
    estimate_global_dsm_stats,
    estimate_metric_pixel_area,
    extract_mask_polygons,
    find_embedded_dsm_band,
    is_nodata_tile,
    normalize_dsm,
    normalize_rgb,
    read_aligned_dsm_window,
    resolve_metric_crs,
    sigmoid,
    validate_model_outputs,
    window_starts,
)
from app.workers.ml.model_loader import get_model_info, get_session

logger = logging.getLogger(__name__)

# Outputs from alphacadastral ONNX contract (verified on alphacadastral_fp32.onnx):
# 0: parcel_logits (1,1,512,512), 1: bldg_logits (1,1,512,512), 2: edge_logits (1,1,512,512),
# 3: road_logits (1,1,512,512), 4: landuse_logits (1,5,512,512), 5: tangent (1,2,512,512)
# Only parcel, building, and road heads are vectorized. edge_logits, landuse_logits, and
# tangent are validated for shape/finiteness but NOT vectorized (semantics/class mappings unverified).
FEATURE_HEADS: List[Tuple[str, int, float, int]] = [
    ("PARCEL", 0, 0.50, 120),
    ("BUILDING", 1, 0.50, 60),
    ("ROAD", 3, 0.45, 100),
]
VECTORIZED_HEAD_NAMES = ("parcel_logits", "bldg_logits", "road_logits")
UNSUPPORTED_HEAD_NAMES = ("edge_logits", "landuse_logits", "tangent")

_INSERT_BATCH_SIZE = 500
_RETRYABLE_EXCEPTIONS = (ConnectionError, TimeoutError)


class InferenceInputError(ValueError):
    """Non-retryable input validation error for Stage 2 ONNX inference."""


def _build_rasterio_env() -> Tuple[AWSSession, dict]:
    settings = get_settings()
    endpoint = os.getenv("AWS_S3_ENDPOINT")
    if not endpoint:
        parsed = urlparse(settings.s3_endpoint_url)
        endpoint = parsed.netloc or "minio:9000"

    aws_session = AWSSession(
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID", settings.s3_access_key),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY", settings.s3_secret_key),
        region_name=os.getenv("AWS_DEFAULT_REGION", settings.s3_region),
        endpoint_url=endpoint,
    )
    gdal_opts = {
        "AWS_HTTPS": os.getenv("AWS_HTTPS", "NO"),
        "AWS_VIRTUAL_HOSTING": os.getenv("AWS_VIRTUAL_HOSTING", "FALSE"),
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "VSI_CACHE": "TRUE",
    }
    return aws_session, gdal_opts


def _psycopg_dsn() -> str:
    return get_settings().database_url.replace("postgresql+psycopg://", "postgresql://", 1)


def _publish_progress(redis_client: Optional[redis.Redis], job_id: str, payload: dict) -> None:
    if redis_client is None:
        return
    try:
        redis_client.publish(f"job:{job_id}", json.dumps(payload))
    except Exception:
        logger.debug("Failed to publish Redis progress event", exc_info=True)


def _update_job_sql(
    conn: psycopg.Connection,
    job_id: str,
    *,
    status: str,
    progress_percent: Optional[int],
    stage: str,
    error_message: Optional[str] = None,
    clear_error: bool = False,
    result_json: Optional[dict] = None,
) -> None:
    completed_at = (
        datetime.now(timezone.utc)
        if status in {"AI_COMPLETED", "READY_FOR_REVIEW", "failed", "AI_COMPLETED_QA_ENQUEUE_FAILED"}
        else None
    )
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE processing_jobs
            SET status = %s,
                progress_percent = COALESCE(%s, progress_percent),
                stage = %s,
                error_message = CASE WHEN %s THEN NULL ELSE COALESCE(%s, error_message) END,
                result_json = CASE
                    WHEN %s::jsonb IS NULL THEN result_json
                    ELSE COALESCE(result_json, '{}'::jsonb) || %s::jsonb
                END,
                completed_at = COALESCE(%s, completed_at),
                updated_at = NOW()
            WHERE id = %s::uuid
            """,
            (
                status,
                progress_percent,
                stage,
                clear_error,
                error_message,
                json.dumps(result_json) if result_json is not None else None,
                json.dumps(result_json) if result_json is not None else None,
                completed_at,
                job_id,
            ),
        )
    conn.commit()


def _create_processing_run(
    conn: psycopg.Connection,
    *,
    run_id: str,
    job_id: str,
    part_id: str,
    ortho_cog_key: str,
    dsm_cog_key: Optional[str],
    tile_size: int,
    tile_stride: int,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO processing_runs (
                id, job_id, part_id, run_type, status,
                ortho_cog_key, dsm_cog_key, tile_size, tile_stride
            )
            VALUES (%s::uuid, %s::uuid, %s, 'onnx_inference', 'running', %s, %s, %s, %s)
            """,
            (run_id, job_id, part_id, ortho_cog_key, dsm_cog_key, tile_size, tile_stride),
        )
    conn.commit()


def _update_processing_run(
    conn: psycopg.Connection,
    run_id: str,
    *,
    status: Optional[str] = None,
    model_filename: Optional[str] = None,
    model_sha256: Optional[str] = None,
    execution_providers: Optional[List[str]] = None,
    preprocessing_config: Optional[dict] = None,
    tiles_total: Optional[int] = None,
    tiles_completed: Optional[int] = None,
    tiles_skipped: Optional[int] = None,
    tiles_failed: Optional[int] = None,
    checkpoint_json: Optional[dict] = None,
    feature_counts: Optional[dict] = None,
    error_message: Optional[str] = None,
    completed: bool = False,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE processing_runs
            SET status = COALESCE(%s, status),
                model_filename = COALESCE(%s, model_filename),
                model_sha256 = COALESCE(%s, model_sha256),
                execution_providers = COALESCE(%s::jsonb, execution_providers),
                preprocessing_config = COALESCE(%s::jsonb, preprocessing_config),
                tiles_total = COALESCE(%s, tiles_total),
                tiles_completed = COALESCE(%s, tiles_completed),
                tiles_skipped = COALESCE(%s, tiles_skipped),
                tiles_failed = COALESCE(%s, tiles_failed),
                checkpoint_json = COALESCE(%s::jsonb, checkpoint_json),
                feature_counts = COALESCE(%s::jsonb, feature_counts),
                error_message = COALESCE(%s, error_message),
                completed_at = CASE WHEN %s THEN NOW() ELSE completed_at END,
                updated_at = NOW()
            WHERE id = %s::uuid
            """,
            (
                status,
                model_filename,
                model_sha256,
                json.dumps(execution_providers) if execution_providers is not None else None,
                json.dumps(preprocessing_config) if preprocessing_config is not None else None,
                tiles_total,
                tiles_completed,
                tiles_skipped,
                tiles_failed,
                json.dumps(checkpoint_json) if checkpoint_json is not None else None,
                json.dumps(feature_counts) if feature_counts is not None else None,
                error_message,
                completed,
                run_id,
            ),
        )
    conn.commit()


def _run_tile_with_retry(
    session,
    input_name: str,
    tile_input: np.ndarray,
    *,
    required_indices: List[int],
    tile_size: int,
    max_retries: int,
):
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            outputs = session.run(None, {input_name: tile_input})
            validate_model_outputs(
                outputs,
                required_indices=required_indices,
                expected_h=tile_size,
                expected_w=tile_size,
                validate_all_outputs=True,
            )
            return outputs
        except Exception as exc:
            last_exc = exc
            if attempt < max_retries:
                logger.warning(
                    "Tile inference failed on attempt %d/%d; retrying",
                    attempt + 1,
                    max_retries + 1,
                    extra={"error": str(exc)},
                )
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _insert_features_batched(cur, rows: List[Tuple]) -> None:
    """Inserts validated polygons in bounded batches, parsing WKT once per row."""
    insert_sql = """
        INSERT INTO cadastral_features (
            id, part_id, job_id, processing_run_id, feature_type, stage, geom,
            owner_name, area_sqm, confidence_score, routing_tier,
            has_overlap, is_locked
        )
        SELECT
            %s::uuid, %s, %s::uuid, %s::uuid, %s, %s, g.geom,
            'Unassigned',
            ROUND(ST_Area(g.geom::geography)::numeric, 2),
            %s, %s,
            FALSE, FALSE
        FROM (
            SELECT ST_Multi(ST_MakeValid(ST_SetSRID(ST_GeomFromText(%s), 4326))) AS geom
        ) AS g
        WHERE NOT ST_IsEmpty(g.geom)
    """
    for start in range(0, len(rows), _INSERT_BATCH_SIZE):
        batch = rows[start : start + _INSERT_BATCH_SIZE]
        formatted = [
            (r[0], r[1], r[2], r[3], r[4], r[5], r[7], r[8], r[6])
            for r in batch
        ]
        cur.executemany(insert_sql, formatted)


@celery_app.task(
    bind=True,
    name="app.workers.tasks.ai_inference_task.run_ai_extraction",
    autoretry_for=_RETRYABLE_EXCEPTIONS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 2},
)
def run_ai_extraction(
    self,
    job_id: str,
    part_id: str,
    cog_key: str,
    dsm_cog_key: Optional[str] = None,
) -> dict:
    """Runs hardened tiled ONNX extraction over a MinIO COG + aligned DSM and records full provenance."""
    settings = get_settings()
    tile_size = settings.ai_tile_size
    stride = settings.ai_tile_stride
    overlap = max(0, tile_size - stride)
    half_overlap = overlap // 2
    max_tile_retries = max(0, int(settings.ai_max_tile_retries))
    required_indices = [head[1] for head in FEATURE_HEADS]
    head_names = [head[0] for head in FEATURE_HEADS]

    vsis3_cog = f"/vsis3/{settings.s3_bucket_cog}/{cog_key}"
    vsis3_dsm = f"/vsis3/{settings.s3_bucket_cog}/{dsm_cog_key}" if dsm_cog_key else None
    aws_session, gdal_opts = _build_rasterio_env()
    run_id = str(uuid4())

    redis_client: Optional[redis.Redis] = None
    try:
        redis_client = redis.from_url(settings.redis_url, decode_responses=True)
    except Exception:
        redis_client = None

    conn = psycopg.connect(_psycopg_dsn())
    tiles_processed = 0
    tiles_skipped = 0
    tiles_failed = 0
    min_area_sqm_map: Dict[str, Optional[float]] = {
        "PARCEL": settings.ai_min_parcel_area_sqm,
        "BUILDING": settings.ai_min_building_area_sqm,
        "ROAD": settings.ai_min_road_area_sqm,
    }
    started_monotonic = time.monotonic()
    completed_tiles: List[List[int]] = []
    failed_tiles: List[List[int]] = []

    try:
        _create_processing_run(
            conn,
            run_id=run_id,
            job_id=job_id,
            part_id=part_id,
            ortho_cog_key=cog_key,
            dsm_cog_key=dsm_cog_key,
            tile_size=tile_size,
            tile_stride=stride,
        )
        _update_job_sql(
            conn,
            job_id,
            status="AI_PROCESSING",
            progress_percent=5,
            stage="loading_onnx_model",
            clear_error=True,
        )
        _publish_progress(
            redis_client,
            job_id,
            {
                "job_id": job_id,
                "run_id": run_id,
                "status": "AI_PROCESSING",
                "stage": "loading_onnx_model",
                "progress_pct": 5,
                "tiles_done": 0,
                "tiles_total": 0,
            },
        )

        session, model_path = get_session()
        model_info = get_model_info()
        input_name = model_info.input_name
        input_type = model_info.input_type

        _update_processing_run(
            conn,
            run_id,
            model_filename=model_info.model_filename,
            model_sha256=model_info.model_sha256,
            execution_providers=model_info.active_providers,
        )

        all_rows: List[Tuple] = []
        counts: Dict[str, int] = {name: 0 for name in head_names}

        with rasterio.Env(session=aws_session, **gdal_opts):
            with rasterio.open(vsis3_cog) as src:
                if src.crs is None:
                    raise InferenceInputError(
                        f"Orthomosaic COG '{cog_key}' is missing CRS metadata."
                    )

                embedded_dsm_band: Optional[int] = None
                if vsis3_dsm is None:
                    embedded_dsm_band = find_embedded_dsm_band(src)
                    if embedded_dsm_band is None:
                        raise InferenceInputError(
                            "Four-channel ONNX inference requires a valid, aligned DSM "
                            "(dsm_cog_key or explicitly labeled embedded elevation band). "
                            "Silent zero-DSM injection is disabled."
                        )

                dsm_src = rasterio.open(vsis3_dsm) if vsis3_dsm else None
                try:
                    width, height = src.width, src.height
                    src_crs = src.crs
                    res_x = abs(float(src.res[0]))
                    res_y = abs(float(src.res[1]))
                    metric_crs = resolve_metric_crs(src_crs, bounds=tuple(src.bounds))
                    pixel_area = estimate_metric_pixel_area(src_crs, tuple(src.bounds), width, height)
                    simplify_tol = max(res_x, res_y) * 1.5
                    crs_warnings: List[str] = []
                    if src_crs.is_geographic or src_crs.to_epsg() == 3857:
                        crs_warnings.append(
                            f"Source CRS '{src_crs}' is non-equal-area; polygon area filtering uses projected '{metric_crs}'."
                        )
                        logger.warning(crs_warnings[-1], extra={"cog_key": cog_key, "part_id": part_id})

                    use_stitching = (width * height) <= settings.ai_max_stitch_pixels
                    stitching_mode = "blend" if use_stitching else "interior_crop"

                    dsm_mode = settings.ai_dsm_normalization
                    if dsm_src is not None:
                        if dsm_src.crs is None:
                            raise InferenceInputError(
                                f"DSM COG '{dsm_cog_key}' is missing CRS metadata."
                            )
                        dsm_share_grid = datasets_share_grid(src, dsm_src)
                        dsm_nodata = float(dsm_src.nodata) if dsm_src.nodata is not None else None
                        g_min, g_max = (
                            estimate_global_dsm_stats(dsm_src, band_index=1)
                            if dsm_mode == "global_minmax"
                            else (None, None)
                        )
                    else:
                        assert embedded_dsm_band is not None
                        dsm_share_grid = True
                        dsm_nodata = float(src.nodata) if src.nodata is not None else None
                        g_min, g_max = (
                            estimate_global_dsm_stats(src, band_index=embedded_dsm_band)
                            if dsm_mode == "global_minmax"
                            else (None, None)
                        )

                    prep_cfg = PreprocessingConfig(
                        rgb_mode=settings.ai_rgb_normalization,
                        dsm_mode=dsm_mode,
                        dsm_min=g_min,
                        dsm_max=g_max,
                        stitching_mode=stitching_mode,
                        normalization_verified_against_training=bool(
                            model_info.custom_metadata.get("normalization")
                        ),
                    )
                    if not prep_cfg.normalization_verified_against_training:
                        logger.warning(
                            "ONNX model has no embedded normalization metadata; using configured defaults",
                            extra={"preprocessing": prep_cfg.to_dict(), "model": model_info.model_filename},
                        )

                    provenance_cfg = {
                        **prep_cfg.to_dict(),
                        "src_crs": str(src_crs),
                        "metric_crs": str(metric_crs),
                        "gsd_x": res_x,
                        "gsd_y": res_y,
                        "metric_pixel_area_sqm": pixel_area,
                        "vectorized_heads": list(VECTORIZED_HEAD_NAMES),
                        "unsupported_heads": list(UNSUPPORTED_HEAD_NAMES),
                        "min_area_sqm_overrides": {k: v for k, v in min_area_sqm_map.items() if v is not None},
                        "crs_warnings": crs_warnings,
                    }

                    x_starts = window_starts(width, tile_size, stride)
                    y_starts = window_starts(height, tile_size, stride)
                    total_tiles = len(x_starts) * len(y_starts)

                    _update_processing_run(
                        conn,
                        run_id,
                        preprocessing_config=provenance_cfg,
                        tiles_total=total_tiles,
                    )
                    _update_job_sql(conn, job_id, status="AI_PROCESSING", progress_percent=10, stage="running_inference")
                    _publish_progress(
                        redis_client,
                        job_id,
                        {
                            "job_id": job_id,
                            "run_id": run_id,
                            "status": "AI_PROCESSING",
                            "stage": "running_inference",
                            "progress_pct": 10,
                            "tiles_done": 0,
                            "tiles_total": total_tiles,
                        },
                    )

                    stitcher = ProbabilityStitcher(height, width, head_names) if use_stitching else None
                    blend_weights = build_blend_weights(tile_size, overlap) if use_stitching else None
                    band_indexes = [1, 2, 3] if src.count >= 3 else [1]

                    for tile_idx, (row_off, col_off) in enumerate(
                        ((y, x) for y in y_starts for x in x_starts),
                        start=1,
                    ):
                        win_w = min(tile_size, width - col_off)
                        win_h = min(tile_size, height - row_off)
                        window = Window(col_off=col_off, row_off=row_off, width=win_w, height=win_h)

                        raw_rgb = src.read(indexes=band_indexes, window=window)
                        if raw_rgb.shape[0] == 1:
                            raw_rgb = np.repeat(raw_rgb, 3, axis=0)
                        valid_mask = src.read_masks(1, window=window)

                        if is_nodata_tile(raw_rgb, nodata_value=src.nodata, valid_mask=valid_mask):
                            tiles_skipped += 1
                            continue

                        rgb_norm = normalize_rgb(raw_rgb, mode=prep_cfg.rgb_mode)
                        if dsm_src is not None:
                            raw_dsm = read_aligned_dsm_window(
                                dsm_src,
                                src,
                                window,
                                band_index=1,
                                share_grid=dsm_share_grid,
                            )
                        else:
                            assert embedded_dsm_band is not None
                            raw_dsm = src.read(indexes=[embedded_dsm_band], window=window).astype(np.float32)

                        dsm_norm = normalize_dsm(
                            raw_dsm,
                            mode=prep_cfg.dsm_mode,
                            global_min=g_min,
                            global_max=g_max,
                            nodata=dsm_nodata,
                        )

                        tile_f32 = np.zeros((1, 4, tile_size, tile_size), dtype=np.float32)
                        tile_f32[0, :3, :win_h, :win_w] = rgb_norm
                        tile_f32[0, 3:4, :win_h, :win_w] = dsm_norm
                        tile_input = cast_tile_for_model(tile_f32, input_type)

                        try:
                            outputs = _run_tile_with_retry(
                                session,
                                input_name,
                                tile_input,
                                required_indices=required_indices,
                                tile_size=tile_size,
                                max_retries=max_tile_retries,
                            )
                        except Exception:
                            tiles_failed += 1
                            failed_tiles.append([row_off, col_off])
                            _update_processing_run(
                                conn,
                                run_id,
                                tiles_completed=tiles_processed,
                                tiles_skipped=tiles_skipped,
                                tiles_failed=tiles_failed,
                                checkpoint_json={
                                    "completed_tiles": completed_tiles[-500:],
                                    "failed_tiles": failed_tiles,
                                },
                            )
                            raise

                        tiles_processed += 1
                        completed_tiles.append([row_off, col_off])

                        if stitcher is not None and blend_weights is not None:
                            head_probs = {
                                ftype: sigmoid(outputs[out_idx][0, 0, :win_h, :win_w])
                                for ftype, out_idx, _, _ in FEATURE_HEADS
                            }
                            stitcher.add_tile(
                                row_off=row_off,
                                col_off=col_off,
                                win_h=win_h,
                                win_w=win_w,
                                weights=blend_weights,
                                head_probs=head_probs,
                            )
                        else:
                            y0 = 0 if row_off == 0 else half_overlap
                            x0 = 0 if col_off == 0 else half_overlap
                            y1 = win_h if (row_off + win_h >= height) else max(y0 + 1, win_h - half_overlap)
                            x1 = win_w if (col_off + win_w >= width) else max(x0 + 1, win_w - half_overlap)
                            crop_window = Window(
                                col_off=col_off + x0,
                                row_off=row_off + y0,
                                width=x1 - x0,
                                height=y1 - y0,
                            )
                            crop_transform = src.window_transform(crop_window)

                            for ftype, out_idx, threshold, min_px in FEATURE_HEADS:
                                probs = sigmoid(outputs[out_idx][0, 0, y0:y1, x0:x1])
                                tile_rows = extract_mask_polygons(
                                    probs,
                                    feature_type=ftype,
                                    threshold=threshold,
                                    min_pixel_area=min_px,
                                    transform=crop_transform,
                                    src_crs=src_crs,
                                    pixel_area=pixel_area,
                                    simplify_tol=simplify_tol,
                                    part_id=part_id,
                                    job_id=job_id,
                                    processing_run_id=run_id,
                                    min_area_sqm=min_area_sqm_map.get(ftype),
                                )
                                if tile_rows:
                                    all_rows.extend(tile_rows)
                                    counts[ftype] += len(tile_rows)

                        if tiles_processed % 5 == 0 or tile_idx == total_tiles:
                            pct = 10 + int((tile_idx / max(1, total_tiles)) * 65)
                            _update_processing_run(
                                conn,
                                run_id,
                                tiles_completed=tiles_processed,
                                tiles_skipped=tiles_skipped,
                                tiles_failed=tiles_failed,
                                checkpoint_json={
                                    "completed_tiles": completed_tiles[-500:],
                                    "failed_tiles": failed_tiles,
                                    "last_tile_idx": tile_idx,
                                },
                            )
                            _update_job_sql(
                                conn,
                                job_id,
                                status="AI_PROCESSING",
                                progress_percent=min(75, pct),
                                stage="running_inference",
                            )
                            _publish_progress(
                                redis_client,
                                job_id,
                                {
                                    "job_id": job_id,
                                    "run_id": run_id,
                                    "status": "AI_PROCESSING",
                                    "stage": "running_inference",
                                    "progress_pct": min(75, pct),
                                    "tiles_done": tiles_processed,
                                    "tiles_total": total_tiles,
                                },
                            )

                    # Vectorize stitched full-raster probability maps seamlessly
                    if stitcher is not None:
                        _update_job_sql(
                            conn,
                            job_id,
                            status="AI_PROCESSING",
                            progress_percent=76,
                            stage="vectorizing_stitched_probs",
                        )
                        for ftype, _, threshold, min_px in FEATURE_HEADS:
                            stitched_probs = stitcher.finalize_head(ftype)
                            head_rows = extract_mask_polygons(
                                stitched_probs,
                                feature_type=ftype,
                                threshold=threshold,
                                min_pixel_area=min_px,
                                transform=src.transform,
                                src_crs=src_crs,
                                pixel_area=pixel_area,
                                simplify_tol=simplify_tol,
                                part_id=part_id,
                                job_id=job_id,
                                processing_run_id=run_id,
                            )
                            if head_rows:
                                all_rows.extend(head_rows)
                                counts[ftype] += len(head_rows)
                finally:
                    if dsm_src is not None:
                        dsm_src.close()

        # Non-destructive atomic swap:
        # 1. Mark previous completed processing_runs as superseded.
        # 2. Mark referenced MAP_1_AI features as is_superseded = TRUE (preserving
        #    topology_flags, reconciliation_result_features, parcel_audit_logs,
        #    and publication snapshots without CASCADE deletions or SET NULL breaks!).
        # 3. Delete ONLY completely unreferenced unlocked MAP_1_AI features.
        # 4. Never touch MAP_2_GT or locked features.
        _update_job_sql(conn, job_id, status="AI_PROCESSING", progress_percent=80, stage="saving_vectors")
        superseded_count = 0
        deleted_count = 0
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE processing_runs
                    SET status = 'superseded', updated_at = NOW()
                    WHERE part_id = %s
                      AND id <> %s::uuid
                      AND status = 'completed'
                    """,
                    (part_id, run_id),
                )
                cur.execute(
                    """
                    UPDATE cadastral_features cf
                    SET is_superseded = TRUE,
                        superseded_by_run_id = %s::uuid,
                        updated_at = NOW()
                    WHERE cf.part_id = %s
                      AND cf.stage = 'MAP_1_AI'
                      AND cf.is_locked = FALSE
                      AND cf.is_superseded = FALSE
                      AND (
                          EXISTS (SELECT 1 FROM parcel_audit_logs pal WHERE pal.feature_id = cf.id)
                          OR EXISTS (
                              SELECT 1 FROM topology_flags tf
                              WHERE tf.feature_a_id = cf.id OR tf.feature_b_id = cf.id
                          )
                          OR EXISTS (
                              SELECT 1 FROM reconciliation_result_features rrf
                              WHERE rrf.cadastral_feature_id = cf.id
                          )
                          OR EXISTS (
                              SELECT 1 FROM publication_snapshot_features psf
                              WHERE psf.feature_id = cf.id
                          )
                      )
                    """,
                    (run_id, part_id),
                )
                superseded_count = int(cur.rowcount or 0) if isinstance(cur.rowcount, int) and cur.rowcount >= 0 else 0
                cur.execute(
                    """
                    DELETE FROM cadastral_features cf
                    WHERE cf.part_id = %s
                      AND cf.stage = 'MAP_1_AI'
                      AND cf.is_locked = FALSE
                      AND cf.is_superseded = FALSE
                      AND NOT EXISTS (SELECT 1 FROM parcel_audit_logs pal WHERE pal.feature_id = cf.id)
                      AND NOT EXISTS (
                          SELECT 1 FROM topology_flags tf
                          WHERE tf.feature_a_id = cf.id OR tf.feature_b_id = cf.id
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM reconciliation_result_features rrf
                          WHERE rrf.cadastral_feature_id = cf.id
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM publication_snapshot_features psf
                          WHERE psf.feature_id = cf.id
                      )
                    """,
                    (part_id,),
                )
                deleted_count = int(cur.rowcount or 0) if isinstance(cur.rowcount, int) and cur.rowcount >= 0 else 0
                if all_rows:
                    _insert_features_batched(cur, all_rows)

        runtime_seconds = round(time.monotonic() - started_monotonic, 3)
        martin_base = settings.martin_public_url.rstrip("/")
        result_payload = {
            "processing_run_id": run_id,
            "ai_model": model_info.model_filename,
            "ai_model_sha256": model_info.model_sha256,
            "ai_providers": model_info.active_providers,
            "ai_input_type": model_info.input_type,
            "dsm_cog_key": dsm_cog_key,
            "dsm_status": "paired" if dsm_cog_key else "embedded",
            "ai_enqueue_status": "completed",
            "vectorized_heads": list(VECTORIZED_HEAD_NAMES),
            "unsupported_heads": list(UNSUPPORTED_HEAD_NAMES),
            "normalization_verified": prep_cfg.normalization_verified_against_training,
            "runtime_seconds": runtime_seconds,
            "superseded_feature_count": superseded_count,
            "deleted_unreferenced_count": deleted_count,
            "tiles_processed": tiles_processed,
            "tiles_skipped": tiles_skipped,
            "tiles_failed": tiles_failed,
            "feature_count": len(all_rows),
            "feature_counts": counts,
            "martin_tile_url": f"{martin_base}/mvt_cadastral_features/{{z}}/{{x}}/{{y}}?part_id={part_id}",
            "martin_flags_url": f"{martin_base}/mvt_topology_flags/{{z}}/{{x}}/{{y}}?part_id={part_id}",
        }
        _update_processing_run(
            conn,
            run_id,
            status="completed",
            tiles_completed=tiles_processed,
            tiles_skipped=tiles_skipped,
            tiles_failed=tiles_failed,
            feature_counts=counts,
            completed=True,
        )
        _update_job_sql(
            conn,
            job_id,
            status="AI_PROCESSING",
            progress_percent=85,
            stage="topology_qa_queued",
            result_json=result_payload,
        )
        _publish_progress(
            redis_client,
            job_id,
            {
                "job_id": job_id,
                "run_id": run_id,
                "status": "AI_PROCESSING",
                "stage": "topology_qa_queued",
                "progress_pct": 85,
                "tiles_done": tiles_processed,
                "tiles_total": tiles_processed + tiles_skipped,
                "feature_count": len(all_rows),
                "feature_counts": counts,
            },
        )

        # Safely dispatch Stage 2.5 QA without losing completed AI run on broker outage
        try:
            celery_app.send_task(
                "app.workers.tasks.topology_task.run_topology_qa",
                kwargs={"job_id": job_id, "part_id": part_id},
                queue="cpu_geo",
                ignore_result=True,
            )
            result_payload["qa_enqueue_status"] = "enqueued"
            logger.info("Dispatched Stage 2.5 topology QA", extra={"job_id": job_id, "part_id": part_id})
        except Exception as enqueue_exc:
            logger.exception(
                "Stage 2 completed but failed to enqueue Stage 2.5 topology QA",
                extra={"job_id": job_id, "part_id": part_id, "run_id": run_id},
            )
            result_payload["qa_enqueue_status"] = "failed"
            result_payload["qa_enqueue_error"] = str(enqueue_exc)
            _update_job_sql(
                conn,
                job_id,
                status="AI_COMPLETED_QA_ENQUEUE_FAILED",
                progress_percent=85,
                stage="qa_enqueue_failed",
                error_message=str(enqueue_exc),
                result_json=result_payload,
            )

        return result_payload

    except Exception as exc:
        logger.exception("Stage 2 AI extraction failed", extra={"job_id": job_id, "part_id": part_id, "run_id": run_id})
        conn.rollback()
        is_retryable = isinstance(exc, _RETRYABLE_EXCEPTIONS)
        current_retries = int(getattr(self.request, "retries", 0) or 0)
        max_retries = int(getattr(self, "max_retries", 0) or 0)
        will_retry = is_retryable and current_retries < max_retries

        _update_processing_run(
            conn,
            run_id,
            status="failed",
            tiles_completed=tiles_processed,
            tiles_skipped=tiles_skipped,
            tiles_failed=tiles_failed,
            checkpoint_json={
                "completed_tiles": completed_tiles[-500:],
                "failed_tiles": failed_tiles,
            },
            error_message=str(exc),
            completed=True,
        )
        if will_retry:
            _update_job_sql(
                conn,
                job_id,
                status="retrying",
                progress_percent=None,
                stage=f"ai_retrying_attempt_{current_retries + 1}",
                error_message=str(exc),
            )
        else:
            _update_job_sql(
                conn,
                job_id,
                status="failed",
                progress_percent=None,
                stage="ai_input_invalid" if isinstance(exc, InferenceInputError) else "ai_failed",
                error_message=str(exc),
            )
        _publish_progress(
            redis_client,
            job_id,
            {
                "job_id": job_id,
                "run_id": run_id,
                "status": "retrying" if will_retry else "failed",
                "stage": f"ai_retrying_attempt_{current_retries + 1}" if will_retry else "ai_failed",
                "error": str(exc),
            },
        )
        raise
    finally:
        conn.close()
        if redis_client is not None:
            redis_client.close()
