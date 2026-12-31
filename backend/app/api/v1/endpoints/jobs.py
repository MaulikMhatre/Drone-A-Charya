import asyncio
import json
import logging
from typing import List, Optional
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
import redis.asyncio as aioredis
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import NotFoundError
from app.core.security import AuthenticatedUser, ensure_part_access, get_current_user
from app.db.session import get_db
from app.models.imagery_asset import ImageryAsset
from app.models.processing_job import ProcessingJob
from app.schemas.job import AssetSummary, JobStatusResponse

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/jobs", tags=["jobs"])

_TERMINAL_STATUSES = {
    "READY_FOR_REVIEW",
    "AI_COMPLETED",
    "AI_COMPLETED_QA_ENQUEUE_FAILED",
    "AI_ENQUEUE_FAILED",
    "completed",
    "failed",
    "FAILED",
}


def _build_job_response(
    job: ProcessingJob,
    db: Optional[Session] = None,
    *,
    api_base_url: Optional[str] = None,
) -> JobStatusResponse:
    settings = get_settings()
    asset_summary = None
    # Emit backend-authenticated tile proxy URLs so browsers never hit unauthenticated
    # internal TiTiler/Martin endpoints directly or see raw S3 bucket paths.
    api_prefix = settings.api_v1_prefix.rstrip("/")
    proxy_root = f"{api_base_url.rstrip('/')}{api_prefix}" if api_base_url else api_prefix

    if job.asset:
        metadata = job.asset.metadata_json or {}
        bounds_wgs84 = metadata.get("bounds_wgs84")
        titiler_cog_url = None
        titiler_tile_url = None
        dsm_filename = None
        dsm_crs = None
        dsm_gsd_x = None
        dsm_gsd_y = None
        dsm_cog_object_key = None
        dsm_titiler_tile_url = None
        dsm_stats = None

        if job.asset.cog_bucket and job.asset.cog_object_key:
            titiler_cog_url = f"cog://{job.asset.id}"
            titiler_tile_url = f"{proxy_root}/tiles/cog/{job.asset.id}/{{z}}/{{x}}/{{y}}"

        if job.asset.dsm_asset_id and db is not None:
            dsm_asset = db.get(ImageryAsset, job.asset.dsm_asset_id)
            if dsm_asset:
                dsm_filename = dsm_asset.filename
                dsm_crs = dsm_asset.crs
                dsm_gsd_x = dsm_asset.gsd_x
                dsm_gsd_y = dsm_asset.gsd_y
                dsm_meta = dsm_asset.metadata_json or {}
                raw_stats = dsm_meta.get("band_stats") or dsm_meta.get("stats") or {}
                if isinstance(raw_stats, dict):
                    b1 = raw_stats.get("1") or raw_stats.get("b1") or raw_stats
                    if isinstance(b1, dict):
                        dsm_stats = b1
                if dsm_asset.cog_bucket and dsm_asset.cog_object_key:
                    dsm_cog_object_key = dsm_asset.cog_object_key
                    rescale_q = ""
                    if dsm_stats and dsm_stats.get("min") is not None and dsm_stats.get("max") is not None:
                        rescale_q = f"&rescale={dsm_stats['min']},{dsm_stats['max']}"
                    dsm_titiler_tile_url = (
                        f"{proxy_root}/tiles/cog/{dsm_asset.id}/{{z}}/{{x}}/{{y}}"
                        f"?colormap_name=terrain{rescale_q}"
                    )

        asset_summary = AssetSummary(
            id=job.asset.id,
            filename=job.asset.filename,
            file_size_bytes=job.asset.file_size_bytes,
            actual_size_bytes=job.asset.actual_size_bytes,
            asset_role=job.asset.asset_role,
            dsm_asset_id=job.asset.dsm_asset_id,
            dsm_status=job.asset.dsm_status,
            dsm_filename=dsm_filename,
            dsm_crs=dsm_crs,
            dsm_gsd_x=dsm_gsd_x,
            dsm_gsd_y=dsm_gsd_y,
            dsm_cog_object_key=dsm_cog_object_key,
            dsm_titiler_tile_url=dsm_titiler_tile_url,
            dsm_stats=dsm_stats,
            status=job.asset.status,
            validation_status=job.asset.validation_status,
            validation_report_json=job.asset.validation_report_json or {},
            raw_sha256=job.asset.raw_sha256,
            cog_bucket=job.asset.cog_bucket,
            cog_object_key=job.asset.cog_object_key,
            cog_sha256=job.asset.cog_sha256,
            cog_verified=bool(job.asset.cog_verified),
            has_overviews=bool(job.asset.has_overviews),
            is_tiled=bool(job.asset.is_tiled),
            crs=job.asset.crs,
            width=job.asset.width,
            height=job.asset.height,
            band_count=job.asset.band_count,
            dtype=job.asset.dtype,
            gsd_x=job.asset.gsd_x,
            gsd_y=job.asset.gsd_y,
            nodata=job.asset.nodata,
            bounds_wgs84=bounds_wgs84,
            titiler_tile_url=titiler_tile_url,
            titiler_cog_url=titiler_cog_url,
            metadata_json=metadata,
        )

    result_json = job.result_json or {}
    part_id = str(job.asset_id)
    martin_ready = job.status in {"READY_FOR_REVIEW", "AI_COMPLETED"}

    return JobStatusResponse(
        id=job.id,
        asset_id=job.asset_id,
        job_type=job.job_type,
        celery_task_id=job.celery_task_id,
        status=job.status,
        progress_percent=job.progress_percent,
        stage=job.stage,
        attempt_count=int(job.attempt_count or 0),
        enqueue_status=job.enqueue_status or "enqueued",
        enqueue_error=job.enqueue_error,
        error_message=job.error_message,
        result_json=result_json,
        feature_count=int(result_json.get("feature_count", 0) or 0),
        feature_counts=result_json.get("feature_counts") or {},
        topology_flag_count=int(result_json.get("topology_flag_count", 0) or 0),
        topology_flag_counts=result_json.get("topology_flag_counts") or {},
        martin_tile_url=(
            f"{proxy_root}/tiles/mvt/mvt_cadastral_features/{{z}}/{{x}}/{{y}}?part_id={quote(part_id, safe='')}"
            if martin_ready
            else None
        ),
        martin_flags_url=(
            f"{proxy_root}/tiles/mvt/mvt_topology_flags/{{z}}/{{x}}/{{y}}?part_id={quote(part_id, safe='')}"
            if martin_ready
            else None
        ),
        started_at=job.started_at,
        completed_at=job.completed_at,
        created_at=job.created_at,
        updated_at=job.updated_at,
        asset=asset_summary,
    )


@router.get("", response_model=List[JobStatusResponse])
def list_jobs(
    request: Request,
    limit: int = Query(default=40, ge=1, le=200),
    asset_role: Optional[str] = Query(default=None, pattern="^(orthomosaic|dsm|dtm)$"),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[JobStatusResponse]:
    """Lists processing jobs strictly scoped to the caller's authorized organization/parts."""
    query = db.query(ProcessingJob).join(ImageryAsset, ProcessingJob.asset_id == ImageryAsset.id)
    if asset_role:
        query = query.filter(ImageryAsset.asset_role == asset_role)

    if not user.is_superadmin and not (user.canonical_role == "admin" and user.allowed_part_ids is None):
        allowed = list(user.allowed_part_ids or ())
        if not allowed:
            return []
        allowed_uuids = []
        for aid in allowed:
            try:
                allowed_uuids.append(UUID(aid))
            except ValueError:
                continue
        if not allowed_uuids:
            return []
        query = query.filter(ImageryAsset.id.in_(allowed_uuids))

    jobs = query.order_by(ProcessingJob.updated_at.desc()).limit(limit).all()
    base_url = str(request.base_url).rstrip("/")
    return [_build_job_response(job, db, api_base_url=base_url) for job in jobs]


@router.get("/{job_id}", response_model=JobStatusResponse)
def get_job_status(
    job_id: UUID,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> JobStatusResponse:
    job = db.get(ProcessingJob, job_id)
    if not job:
        raise NotFoundError(f"Job {job_id} not found.")
    ensure_part_access(user, str(job.asset_id))
    base_url = str(request.base_url).rstrip("/")
    return _build_job_response(job, db, api_base_url=base_url)


@router.get("/{job_id}/stream")
async def stream_job_progress(
    job_id: UUID,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Streams real-time job progress updates over SSE backed by Redis Pub/Sub (authorized)."""
    job = db.get(ProcessingJob, job_id)
    if not job:
        raise NotFoundError(f"Job {job_id} not found.")
    ensure_part_access(user, str(job.asset_id))

    settings = get_settings()
    initial_payload = {
        "job_id": str(job.id),
        "status": job.status,
        "stage": job.stage,
        "progress_pct": job.progress_percent,
    }

    async def event_generator():
        yield f"data: {json.dumps(initial_payload)}\n\n"
        if job.status in _TERMINAL_STATUSES:
            return

        r = aioredis.from_url(settings.redis_url, decode_responses=True)
        pubsub = r.pubsub()
        channel = f"job:{job_id}"
        try:
            await pubsub.subscribe(channel)
            while True:
                if await request.is_disconnected():
                    break
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message and message.get("data"):
                    raw_data = message["data"]
                    yield f"data: {raw_data}\n\n"
                    try:
                        parsed = json.loads(raw_data)
                        if parsed.get("status") in _TERMINAL_STATUSES:
                            break
                    except json.JSONDecodeError:
                        pass
                else:
                    yield ": keep-alive\n\n"
                    await asyncio.sleep(0.5)
        except Exception:
            logger.debug("SSE stream ended with exception for job %s", job_id, exc_info=True)
        finally:
            try:
                await pubsub.unsubscribe(channel)
                await pubsub.close()
            finally:
                await r.aclose()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
