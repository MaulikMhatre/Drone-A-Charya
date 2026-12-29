from datetime import datetime, timezone
import json
import logging
import math
import os
import tempfile
from uuid import UUID

from geoalchemy2.shape import from_shape
import redis
from shapely.geometry import box

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models.imagery_asset import ImageryAsset
from app.models.processing_job import ProcessingJob
from app.services.raster_service import (
    compute_sha256,
    convert_to_cog,
    validate_raster,
    verify_cog_compliance,
)
from app.services.storage_service import StorageService
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

_RETRYABLE_EXCEPTIONS = (ConnectionError, TimeoutError)


class RasterValidationFailedError(ValueError):
    """Non-retryable error raised when an uploaded GeoTIFF fails Stage 1 validation."""


def _resolve_tmp_parent(configured_dir: str | None) -> str | None:
    if not configured_dir:
        return None
    try:
        os.makedirs(configured_dir, exist_ok=True)
        if os.access(configured_dir, os.W_OK):
            return configured_dir
    except OSError:
        logger.debug("Configured worker_tmp_dir unavailable; using OS temp", extra={"dir": configured_dir})
    return None


def _publish_job_progress(job: ProcessingJob) -> None:
    """Publishes Stage 1 progress events to Redis Pub/Sub so SSE UI streams stay live."""
    try:
        settings = get_settings()
        client = redis.from_url(settings.redis_url, decode_responses=True)
        try:
            payload = {
                "job_id": str(job.id),
                "status": job.status,
                "stage": job.stage,
                "progress_pct": int(job.progress_percent or 0),
                "error": job.error_message,
            }
            client.publish(f"job:{job.id}", json.dumps(payload))
        finally:
            client.close()
    except Exception:
        logger.debug("Failed to publish Stage 1 Redis progress event", exc_info=True)


def _update_job(
    db,
    job: ProcessingJob,
    *,
    status: str,
    progress_percent: int,
    stage: str,
    error_message: str | None = None,
    result_json: dict | None = None,
    clear_error: bool = False,
) -> None:
    job.status = status
    job.progress_percent = max(0, min(100, int(progress_percent)))
    job.stage = stage
    if clear_error:
        job.error_message = None
    elif error_message is not None:
        job.error_message = error_message
    if result_json is not None:
        job.result_json = result_json
    if status == "processing" and job.started_at is None:
        job.started_at = datetime.now(timezone.utc)
    if status in {"completed", "failed"}:
        job.completed_at = datetime.now(timezone.utc)
    db.commit()
    _publish_job_progress(job)


def _cog_object_key(asset: ImageryAsset) -> str:
    if asset.asset_role == "orthomosaic":
        return f"cogs/{asset.id}/orthomosaic_cog.tif"
    return f"cogs/{asset.id}/{asset.asset_role}_cog.tif"


@celery_app.task(
    bind=True,
    name="app.workers.tasks.cog_task.convert_to_cog_task",
    autoretry_for=_RETRYABLE_EXCEPTIONS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def convert_to_cog_task(self, asset_id: str, job_id: str) -> dict:
    """Downloads raw GeoTIFF, validates integrity/CRS/DSM, converts to verified COG, and gates Stage 2."""
    settings = get_settings()
    storage = StorageService(settings)
    db = SessionLocal()

    asset_uuid = UUID(asset_id)
    job_uuid = UUID(job_id)

    try:
        asset = db.get(ImageryAsset, asset_uuid)
        job = db.get(ProcessingJob, job_uuid)
        if not asset or not job:
            raise RasterValidationFailedError(f"Asset ({asset_id}) or Job ({job_id}) not found.")

        # Idempotent guard against duplicate Celery task redelivery
        if asset.status == "ready" and asset.cog_verified and asset.cog_object_key:
            logger.info(
                "Asset already converted and verified; returning existing COG result",
                extra={"asset_id": asset_id, "job_id": job_id},
            )
            return dict(job.result_json or {"cog_object_key": asset.cog_object_key})

        job.attempt_count = int(job.attempt_count or 0) + 1
        asset.status = "processing"
        asset.validation_status = "pending"
        _update_job(
            db,
            job,
            status="processing",
            progress_percent=5,
            stage="downloading_raw",
            clear_error=True,
        )

        tmp_parent = _resolve_tmp_parent(settings.worker_tmp_dir)
        with tempfile.TemporaryDirectory(prefix="drone_cog_", dir=tmp_parent) as tmp_dir:
            raw_path = os.path.join(tmp_dir, "input.tif")
            cog_path = os.path.join(tmp_dir, "output_cog.tif")

            storage.download_file(asset.raw_bucket, asset.raw_object_key, raw_path)

            actual_size = os.path.getsize(raw_path)
            asset.actual_size_bytes = actual_size
            if actual_size != asset.file_size_bytes:
                asset.validation_status = "invalid"
                asset.validation_report_json = {
                    "is_valid": False,
                    "errors": [
                        f"Downloaded size mismatch: expected {asset.file_size_bytes} bytes, got {actual_size} bytes."
                    ],
                }
                db.commit()
                raise RasterValidationFailedError(
                    asset.validation_report_json["errors"][0]
                )

            _update_job(db, job, status="processing", progress_percent=18, stage="verifying_checksum")
            raw_sha256 = compute_sha256(raw_path)
            asset.raw_sha256 = raw_sha256

            expected_sha256 = (asset.metadata_json or {}).get("expected_sha256")
            if expected_sha256 and raw_sha256 != expected_sha256.lower():
                msg = (
                    f"Raw file SHA-256 mismatch: expected {expected_sha256.lower()}, "
                    f"computed {raw_sha256}."
                )
                asset.validation_status = "invalid"
                asset.validation_report_json = {
                    "is_valid": False,
                    "errors": [msg],
                }
                db.commit()
                raise RasterValidationFailedError(msg)

            asset.status = "validating"
            _update_job(db, job, status="processing", progress_percent=28, stage="validating_raster")
            report = validate_raster(
                raw_path,
                asset_role=asset.asset_role,
                max_dimension=settings.max_raster_dimension,
            )

            asset.validation_status = report.validation_status
            asset.validation_report_json = report.to_report_dict()
            asset.band_descriptions = report.band_descriptions
            asset.color_interp = report.color_interp

            # Preserve explicit 'paired' DSM status if user already linked a DSM asset
            if asset.asset_role == "orthomosaic" and asset.dsm_status != "paired":
                asset.dsm_status = report.dsm_status
            elif asset.asset_role in {"dsm", "dtm"}:
                asset.dsm_status = "not_applicable"

            if not report.is_valid:
                db.commit()
                raise RasterValidationFailedError("; ".join(report.errors))

            asset.status = "processing"
            _update_job(db, job, status="processing", progress_percent=42, stage="converting_to_cog")

            conversion_engine = convert_to_cog(
                raw_path,
                cog_path,
                dtype=report.dtype,
                blocksize=512,
                num_threads=2,
            )

            _update_job(db, job, status="processing", progress_percent=70, stage="verifying_cog")
            cog_check = verify_cog_compliance(
                cog_path,
                expected_crs=report.crs,
                expected_width=report.width,
                expected_height=report.height,
                expected_band_count=report.band_count,
                blocksize=512,
            )
            if not cog_check.is_compliant:
                raise RasterValidationFailedError(
                    "Generated COG failed compliance verification: " + "; ".join(cog_check.errors)
                )

            cog_object_key = _cog_object_key(asset)
            _update_job(db, job, status="processing", progress_percent=85, stage="uploading_cog")
            storage.upload_file(
                cog_path,
                settings.s3_bucket_cog,
                cog_object_key,
                metadata={
                    "sha256": cog_check.cog_sha256 or "",
                    "source-asset-id": str(asset.id),
                    "asset-role": asset.asset_role,
                },
            )

            footprint_geom = None
            if cog_check.bounds_wgs84:
                west, south, east, north = cog_check.bounds_wgs84
                footprint_geom = from_shape(box(west, south, east, north), srid=4326)

            asset.cog_bucket = settings.s3_bucket_cog
            asset.cog_object_key = cog_object_key
            asset.cog_sha256 = cog_check.cog_sha256
            asset.cog_size_bytes = cog_check.cog_size_bytes
            asset.cog_verified = True
            asset.has_overviews = cog_check.has_overviews
            asset.is_tiled = cog_check.is_tiled
            asset.crs = cog_check.crs
            asset.width = cog_check.width
            asset.height = cog_check.height
            asset.band_count = cog_check.band_count
            asset.dtype = cog_check.dtype
            asset.gsd_x = cog_check.gsd_x
            asset.gsd_y = cog_check.gsd_y
            nodata_val = cog_check.nodata
            nodata_is_nan = isinstance(nodata_val, float) and math.isnan(nodata_val)
            asset.nodata = nodata_val if (nodata_val is not None and math.isfinite(nodata_val)) else None
            asset.footprint = footprint_geom
            asset.metadata_json = {
                **(asset.metadata_json or {}),
                "nodata_is_nan": nodata_is_nan,
                "bounds_wgs84": cog_check.bounds_wgs84,
                "transform": cog_check.transform,
                "cog_size_bytes": cog_check.cog_size_bytes,
                "cog_compression": cog_check.compression,
                "cog_predictor": cog_check.predictor,
                "cog_engine": conversion_engine,
                "overviews": cog_check.overviews,
                "block_shapes": cog_check.block_shapes,
                "has_rgb": report.has_rgb,
                "warnings": report.warnings,
            }
            asset.status = "ready"
            asset.error_message = None

            result_payload = {
                "cog_bucket": asset.cog_bucket,
                "cog_object_key": asset.cog_object_key,
                "cog_sha256": asset.cog_sha256,
                "raw_sha256": asset.raw_sha256,
                "cog_verified": True,
                "bounds_wgs84": cog_check.bounds_wgs84,
                "crs": asset.crs,
                "asset_role": asset.asset_role,
                "validation_status": asset.validation_status,
                "dsm_status": asset.dsm_status,
                "warnings": report.warnings,
                "part_id": str(asset.id),
            }

            # Non-orthomosaic elevation assets stop cleanly at Stage 1
            if asset.asset_role in {"dsm", "dtm"}:
                result_payload["ai_enqueue_status"] = "not_applicable"
                _update_job(
                    db,
                    job,
                    status="completed",
                    progress_percent=100,
                    stage="completed_dsm_ready",
                    result_json=result_payload,
                )
                return result_payload

            # CRITICAL DSM GATE: Never enqueue 4-channel AI inference when DSM is missing
            if asset.dsm_status not in {"paired", "embedded"}:
                result_payload["ai_enqueue_status"] = "blocked_missing_dsm"
                result_payload["message"] = (
                    "Stage 1 completed. Four-channel AI inference is blocked until a valid, "
                    "aligned DSM is paired."
                )
                _update_job(
                    db,
                    job,
                    status="completed",
                    progress_percent=100,
                    stage="completed_awaiting_dsm",
                    result_json=result_payload,
                )
                logger.info(
                    "Stage 1 complete; AI inference blocked due to missing DSM",
                    extra={"job_id": str(job.id), "asset_id": str(asset.id), "dsm_status": asset.dsm_status},
                )
                return result_payload

            # DSM is paired or explicitly embedded: resolve paired DSM COG key if applicable
            dsm_cog_key = None
            if asset.dsm_status == "paired":
                if not asset.dsm_asset_id:
                    result_payload["ai_enqueue_status"] = "blocked_missing_dsm"
                    _update_job(
                        db,
                        job,
                        status="completed",
                        progress_percent=100,
                        stage="completed_awaiting_dsm",
                        result_json=result_payload,
                    )
                    return result_payload
                dsm_asset = db.get(ImageryAsset, asset.dsm_asset_id)
                if not dsm_asset or dsm_asset.status != "ready" or not dsm_asset.cog_object_key:
                    result_payload["ai_enqueue_status"] = "blocked_dsm_not_ready"
                    _update_job(
                        db,
                        job,
                        status="completed",
                        progress_percent=100,
                        stage="completed_awaiting_dsm",
                        result_json=result_payload,
                    )
                    return result_payload
                dsm_cog_key = dsm_asset.cog_object_key

            # Persist AI_QUEUED before publishing so broker errors never lose Stage 1 completion
            result_payload["ai_enqueue_status"] = "pending"
            _update_job(
                db,
                job,
                status="AI_QUEUED",
                progress_percent=100,
                stage="ai_queued",
                result_json=result_payload,
            )

            try:
                celery_app.send_task(
                    "app.workers.tasks.ai_inference_task.run_ai_extraction",
                    kwargs={
                        "job_id": str(job.id),
                        "part_id": str(asset.id),
                        "cog_key": asset.cog_object_key,
                        "dsm_cog_key": dsm_cog_key,
                    },
                    queue="ml_onnx",
                    ignore_result=True,
                )
                job.enqueue_status = "enqueued"
                job.enqueue_error = None
                result_payload["ai_enqueue_status"] = "enqueued"
                job.result_json = result_payload
                db.commit()
                logger.info(
                    "Enqueued Stage 2 AI extraction",
                    extra={
                        "job_id": str(job.id),
                        "asset_id": str(asset.id),
                        "cog_key": asset.cog_object_key,
                        "dsm_cog_key": dsm_cog_key,
                    },
                )
            except Exception as enqueue_exc:
                logger.exception(
                    "Stage 1 succeeded but failed to enqueue Stage 2 AI task",
                    extra={"job_id": str(job.id), "asset_id": str(asset.id)},
                )
                job.enqueue_status = "failed"
                job.enqueue_error = str(enqueue_exc)
                result_payload["ai_enqueue_status"] = "failed"
                result_payload["ai_enqueue_error"] = str(enqueue_exc)
                _update_job(
                    db,
                    job,
                    status="AI_ENQUEUE_FAILED",
                    progress_percent=100,
                    stage="ai_enqueue_failed",
                    error_message=str(enqueue_exc),
                    result_json=result_payload,
                )

            return result_payload

    except Exception as exc:
        logger.exception("COG conversion failed", extra={"asset_id": asset_id, "job_id": job_id})
        db.rollback()
        asset = db.get(ImageryAsset, asset_uuid)
        job = db.get(ProcessingJob, job_uuid)

        is_retryable = isinstance(exc, _RETRYABLE_EXCEPTIONS)
        current_retries = int(getattr(self.request, "retries", 0) or 0)
        max_retries = int(getattr(self, "max_retries", 0) or 0)
        will_retry = is_retryable and current_retries < max_retries

        if will_retry:
            if asset and asset.status != "ready":
                asset.status = "processing"
                asset.error_message = str(exc)
            if job:
                _update_job(
                    db,
                    job,
                    status="retrying",
                    progress_percent=job.progress_percent,
                    stage=f"retrying_attempt_{current_retries + 1}",
                    error_message=str(exc),
                )
        else:
            if asset and asset.status != "ready":
                asset.status = "failed"
                asset.error_message = str(exc)
            if job:
                failure_stage = (
                    "validation_failed"
                    if isinstance(exc, RasterValidationFailedError)
                    else "failed"
                )
                _update_job(
                    db,
                    job,
                    status="failed",
                    progress_percent=job.progress_percent,
                    stage=failure_stage,
                    error_message=str(exc),
                )
        raise
    finally:
        db.close()
