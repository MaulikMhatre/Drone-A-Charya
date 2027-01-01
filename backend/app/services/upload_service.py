import logging
import math
import re
import uuid
from pathlib import PurePath
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, NotFoundError, StorageError, ValidationError
from app.models.imagery_asset import ImageryAsset
from app.models.processing_job import ProcessingJob
from app.schemas.upload import (
    PairDsmRequest,
    PairDsmResponse,
    PresignedPart,
    SignPartsRequest,
    SignPartsResponse,
    UploadAbortRequest,
    UploadAbortResponse,
    UploadCompleteRequest,
    UploadCompleteResponse,
    UploadInitRequest,
    UploadInitResponse,
)
from app.services.raster_service import validate_dsm_alignment
from app.services.storage_service import StorageService
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_COMPLETED_ASSET_STATES = {"uploaded", "validating", "processing", "ready"}


def _sanitize_filename(filename: str) -> str:
    base = PurePath(filename).name
    sanitized = _SAFE_NAME_RE.sub("_", base).strip("._")
    return sanitized or "orthomosaic.tif"


class UploadService:
    def __init__(
        self,
        storage: StorageService | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.storage = storage or StorageService(self.settings)

    def _enqueue_cog_job(self, db: Session, asset: ImageryAsset, job: ProcessingJob) -> None:
        """Safely dispatches COG conversion task and records enqueue outcome durably."""
        try:
            task = celery_app.send_task(
                "app.workers.tasks.cog_task.convert_to_cog_task",
                args=[str(asset.id), str(job.id)],
                queue="cpu_geo",
                ignore_result=True,
            )
            job.celery_task_id = task.id
            job.enqueue_status = "enqueued"
            job.enqueue_error = None
        except Exception as exc:
            logger.exception(
                "Failed to enqueue COG conversion task",
                extra={"asset_id": str(asset.id), "job_id": str(job.id)},
            )
            job.enqueue_status = "failed"
            job.enqueue_error = str(exc)
        db.commit()
        db.refresh(job)

    def _find_latest_cog_job(self, db: Session, asset_id: uuid.UUID) -> Optional[ProcessingJob]:
        stmt = (
            select(ProcessingJob)
            .where(ProcessingJob.asset_id == asset_id, ProcessingJob.job_type == "cog_conversion")
            .order_by(ProcessingJob.created_at.desc())
            .limit(1)
        )
        return db.scalars(stmt).first()

    def init_upload(
        self,
        db: Session,
        payload: UploadInitRequest,
        *,
        organization_id: Optional[uuid.UUID] = None,
        created_by_user_id: Optional[uuid.UUID] = None,
    ) -> UploadInitResponse:
        if payload.file_size_bytes > self.settings.max_upload_size_bytes:
            raise ValidationError(
                f"File exceeds maximum allowed size of {self.settings.max_upload_size_bytes} bytes."
            )

        if payload.source_asset_id is not None:
            source = db.get(ImageryAsset, payload.source_asset_id)
            if not source:
                raise NotFoundError(f"Source asset {payload.source_asset_id} not found.")

        asset_id = uuid.uuid4()
        safe_filename = _sanitize_filename(payload.filename)
        object_key = f"raw/{asset_id}/{safe_filename}"
        bucket = self.settings.s3_bucket_raw
        part_size = self.settings.multipart_part_size_bytes
        total_parts = max(1, math.ceil(payload.file_size_bytes / part_size))

        upload_id = self.storage.create_multipart_upload(
            bucket=bucket,
            object_key=object_key,
            content_type=payload.content_type,
        )

        initial_dsm_status = "not_applicable" if payload.asset_role in {"dsm", "dtm"} else "unknown"
        metadata_json = {}
        if payload.expected_sha256:
            metadata_json["expected_sha256"] = payload.expected_sha256

        asset = ImageryAsset(
            id=asset_id,
            filename=payload.filename,
            content_type=payload.content_type,
            file_size_bytes=payload.file_size_bytes,
            asset_role=payload.asset_role,
            organization_id=organization_id,
            created_by_user_id=created_by_user_id,
            source_asset_id=payload.source_asset_id,
            dsm_status=initial_dsm_status,
            raw_bucket=bucket,
            raw_object_key=object_key,
            upload_id=upload_id,
            status="uploading",
            validation_status="pending",
            metadata_json=metadata_json,
        )
        try:
            db.add(asset)
            db.commit()
            db.refresh(asset)
        except Exception:
            db.rollback()
            # Clean up orphaned multipart upload if DB persistence fails
            try:
                self.storage.abort_multipart_upload(bucket, object_key, upload_id)
            except StorageError:
                logger.warning(
                    "Failed to abort orphan multipart upload after DB error",
                    extra={"object_key": object_key, "upload_id": upload_id},
                )
            raise

        return UploadInitResponse(
            asset_id=asset.id,
            upload_id=upload_id,
            object_key=object_key,
            bucket=bucket,
            part_size_bytes=part_size,
            total_parts=total_parts,
            expires_in_seconds=self.settings.s3_presign_expiry_seconds,
        )

    def sign_parts(self, db: Session, payload: SignPartsRequest) -> SignPartsResponse:
        asset = db.get(ImageryAsset, payload.asset_id)
        if not asset:
            raise NotFoundError(f"Asset {payload.asset_id} not found.")
        if asset.upload_id != payload.upload_id:
            raise ValidationError("Upload ID does not match the imagery asset.")
        if asset.status != "uploading":
            raise ConflictError(f"Asset is in '{asset.status}' state and cannot accept parts.")

        signed_parts = [
            PresignedPart(
                part_number=part_number,
                url=self.storage.sign_upload_part(
                    bucket=asset.raw_bucket,
                    object_key=asset.raw_object_key,
                    upload_id=payload.upload_id,
                    part_number=part_number,
                ),
            )
            for part_number in payload.part_numbers
        ]

        return SignPartsResponse(
            asset_id=asset.id,
            upload_id=payload.upload_id,
            parts=signed_parts,
        )

    def complete_upload(self, db: Session, payload: UploadCompleteRequest) -> UploadCompleteResponse:
        asset = db.get(ImageryAsset, payload.asset_id)
        if not asset:
            raise NotFoundError(f"Asset {payload.asset_id} not found.")
        if asset.upload_id != payload.upload_id:
            raise ValidationError("Upload ID does not match the imagery asset.")

        # Idempotency guard: avoid re-calling S3 complete or spawning duplicate jobs
        if asset.status in _COMPLETED_ASSET_STATES:
            existing_job = self._find_latest_cog_job(db, asset.id)
            if existing_job is not None:
                if existing_job.enqueue_status != "enqueued" and existing_job.status == "queued":
                    self._enqueue_cog_job(db, asset, existing_job)
                msg = (
                    "Upload already completed; recovered COG task enqueue."
                    if existing_job.enqueue_status == "enqueued"
                    else "Upload already completed; COG task enqueue failed and requires retry."
                )
                return UploadCompleteResponse(
                    asset_id=asset.id,
                    job_id=existing_job.id,
                    status=existing_job.status,
                    raw_object_key=asset.raw_object_key,
                    enqueue_status=existing_job.enqueue_status,
                    idempotent_replay=True,
                    message=msg,
                )

        if asset.status in {"aborted", "failed"}:
            raise ConflictError(
                f"Asset is in '{asset.status}' state and cannot complete upload."
            )

        # Ensure expected part numbers are contiguous starting from 1
        expected_parts = max(1, math.ceil(asset.file_size_bytes / self.settings.multipart_part_size_bytes))
        provided_numbers = [p.part_number for p in payload.parts]
        if provided_numbers != list(range(1, expected_parts + 1)):
            raise ValidationError(
                f"Expected parts 1..{expected_parts}, received {len(provided_numbers)} part(s)."
            )

        # Reject conflicting expected_sha256 values between init and complete
        init_sha = (asset.metadata_json or {}).get("expected_sha256")
        if payload.expected_sha256:
            if init_sha and init_sha != payload.expected_sha256:
                raise ValidationError(
                    "expected_sha256 does not match the checksum provided at upload initialization."
                )
            asset.metadata_json = {**(asset.metadata_json or {}), "expected_sha256": payload.expected_sha256}

        boto_parts = [
            {"PartNumber": part.part_number, "ETag": part.etag}
            for part in payload.parts
        ]
        self.storage.complete_multipart_upload(
            bucket=asset.raw_bucket,
            object_key=asset.raw_object_key,
            upload_id=payload.upload_id,
            parts=boto_parts,
        )

        # Server-side size & ETag verification against assembled object in S3/MinIO
        obj_meta = self.storage.head_object(asset.raw_bucket, asset.raw_object_key)
        actual_size = int(obj_meta.get("content_length", 0))
        asset.actual_size_bytes = actual_size
        asset.raw_etag = obj_meta.get("etag")

        if actual_size <= 0 or actual_size > self.settings.max_upload_size_bytes:
            asset.status = "failed"
            asset.error_message = (
                f"Uploaded object size ({actual_size} bytes) is invalid or exceeds limit."
            )
            db.commit()
            try:
                self.storage.delete_object(asset.raw_bucket, asset.raw_object_key)
            except StorageError:
                logger.warning("Failed to delete invalid uploaded object", extra={"key": asset.raw_object_key})
            raise ValidationError(asset.error_message)

        if actual_size != asset.file_size_bytes:
            asset.status = "failed"
            asset.error_message = (
                f"Uploaded size mismatch: declared {asset.file_size_bytes} bytes, "
                f"received {actual_size} bytes."
            )
            db.commit()
            try:
                self.storage.delete_object(asset.raw_bucket, asset.raw_object_key)
            except StorageError:
                logger.warning("Failed to delete mismatched uploaded object", extra={"key": asset.raw_object_key})
            raise ValidationError(asset.error_message)

        # Commit durable job record BEFORE publishing to broker (prevents lost jobs on Redis outage)
        asset.status = "uploaded"
        asset.error_message = None

        job = ProcessingJob(
            asset_id=asset.id,
            job_type="cog_conversion",
            status="queued",
            progress_percent=0,
            stage="queued",
            enqueue_status="pending",
        )
        db.add(job)
        db.commit()
        db.refresh(job)

        self._enqueue_cog_job(db, asset, job)

        if job.enqueue_status == "enqueued":
            message = "Upload completed and COG conversion queued."
        else:
            message = (
                "Upload completed and stored durably, but task queue enqueue failed. "
                "Retry /uploads/complete or /uploads/jobs/{job_id}/retry-enqueue."
            )

        return UploadCompleteResponse(
            asset_id=asset.id,
            job_id=job.id,
            status=job.status,
            raw_object_key=asset.raw_object_key,
            enqueue_status=job.enqueue_status,
            idempotent_replay=False,
            message=message,
        )

    def abort_upload(self, db: Session, payload: UploadAbortRequest) -> UploadAbortResponse:
        asset = db.get(ImageryAsset, payload.asset_id)
        if not asset:
            raise NotFoundError(f"Asset {payload.asset_id} not found.")
        if asset.upload_id != payload.upload_id:
            raise ValidationError("Upload ID does not match the imagery asset.")

        if asset.status == "aborted":
            return UploadAbortResponse(
                asset_id=asset.id,
                status=asset.status,
                aborted_remote_upload=False,
                message="Upload was already aborted.",
            )

        if asset.status != "uploading":
            raise ConflictError(
                f"Cannot abort upload while asset is in '{asset.status}' state."
            )

        aborted_remote = self.storage.abort_multipart_upload(
            bucket=asset.raw_bucket,
            object_key=asset.raw_object_key,
            upload_id=payload.upload_id,
        )
        asset.status = "aborted"
        asset.error_message = payload.reason or "Aborted by user."
        db.commit()

        return UploadAbortResponse(
            asset_id=asset.id,
            status=asset.status,
            aborted_remote_upload=aborted_remote,
            message="Multipart upload aborted and cleaned up.",
        )

    def retry_enqueue(self, db: Session, job_id: uuid.UUID) -> UploadCompleteResponse:
        job = db.get(ProcessingJob, job_id)
        if not job:
            raise NotFoundError(f"Job {job_id} not found.")
        asset = db.get(ImageryAsset, job.asset_id)
        if not asset:
            raise NotFoundError(f"Asset {job.asset_id} not found.")

        if job.job_type != "cog_conversion":
            raise ValidationError(f"Unsupported job_type '{job.job_type}' for COG enqueue retry.")
        if job.status != "queued":
            raise ConflictError(f"Job is in '{job.status}' state and does not need COG enqueue retry.")
        if job.enqueue_status == "enqueued":
            return UploadCompleteResponse(
                asset_id=asset.id,
                job_id=job.id,
                status=job.status,
                raw_object_key=asset.raw_object_key,
                enqueue_status=job.enqueue_status,
                idempotent_replay=True,
                message="Job is already enqueued.",
            )

        self._enqueue_cog_job(db, asset, job)
        return UploadCompleteResponse(
            asset_id=asset.id,
            job_id=job.id,
            status=job.status,
            raw_object_key=asset.raw_object_key,
            enqueue_status=job.enqueue_status,
            idempotent_replay=False,
            message=(
                "COG conversion task re-enqueued."
                if job.enqueue_status == "enqueued"
                else f"Re-enqueue failed: {job.enqueue_error}"
            ),
        )

    def pair_dsm(self, db: Session, payload: PairDsmRequest) -> PairDsmResponse:
        ortho = db.get(ImageryAsset, payload.ortho_asset_id)
        dsm = db.get(ImageryAsset, payload.dsm_asset_id)
        if not ortho:
            raise NotFoundError(f"Orthomosaic asset {payload.ortho_asset_id} not found.")
        if not dsm:
            raise NotFoundError(f"DSM asset {payload.dsm_asset_id} not found.")
        if ortho.id == dsm.id:
            raise ValidationError("Cannot pair an asset with itself.")
        if ortho.asset_role != "orthomosaic":
            raise ValidationError("Target asset must have asset_role='orthomosaic'.")
        if dsm.asset_role not in {"dsm", "dtm"}:
            raise ValidationError("Elevation asset must have asset_role='dsm' or 'dtm'.")
        if ortho.status != "ready" or not ortho.cog_verified:
            raise ConflictError("Orthomosaic must complete Stage 1 COG verification before DSM pairing.")
        if dsm.status != "ready" or not dsm.cog_verified:
            raise ConflictError("DSM/DTM asset must complete Stage 1 COG verification before pairing.")
        if ortho.validation_status not in {"valid", "valid_with_warnings"}:
            raise ValidationError("Orthomosaic validation status does not allow DSM pairing.")
        if dsm.validation_status not in {"valid", "valid_with_warnings"}:
            raise ValidationError("DSM/DTM validation status does not allow pairing.")

        ortho_meta = {
            "crs": ortho.crs,
            "width": ortho.width,
            "height": ortho.height,
            "gsd_x": ortho.gsd_x,
            "gsd_y": ortho.gsd_y,
            "bounds_wgs84": (ortho.metadata_json or {}).get("bounds_wgs84"),
            "transform": (ortho.metadata_json or {}).get("transform"),
        }
        dsm_meta = {
            "crs": dsm.crs,
            "width": dsm.width,
            "height": dsm.height,
            "gsd_x": dsm.gsd_x,
            "gsd_y": dsm.gsd_y,
            "bounds_wgs84": (dsm.metadata_json or {}).get("bounds_wgs84"),
            "transform": (dsm.metadata_json or {}).get("transform"),
        }

        alignment = validate_dsm_alignment(
            ortho_meta,
            dsm_meta,
            max_resolution_ratio=self.settings.max_dsm_resolution_ratio,
        )
        alignment_dict = alignment.to_dict()

        if not alignment.is_aligned:
            ortho.dsm_status = "incompatible"
            ortho.metadata_json = {
                **(ortho.metadata_json or {}),
                "last_dsm_alignment_error": alignment_dict,
            }
            db.commit()
            raise ValidationError(
                "DSM is not aligned or compatible with the orthomosaic.",
                details=alignment_dict,
            )

        ortho.dsm_asset_id = dsm.id
        ortho.dsm_status = "paired"
        ortho.metadata_json = {
            **(ortho.metadata_json or {}),
            "dsm_alignment": alignment_dict,
        }
        dsm.source_asset_id = ortho.id
        db.commit()

        return PairDsmResponse(
            ortho_asset_id=ortho.id,
            dsm_asset_id=dsm.id,
            dsm_status=ortho.dsm_status,
            alignment=alignment_dict,
            message=(
                "DSM paired and alignment verified. Ready for Stage 2 inference when explicitly triggered."
            ),
        )

    def run_ai_for_job(self, db: Session, job_id: uuid.UUID) -> UploadCompleteResponse:
        """Explicitly dispatches Stage 2 ONNX extraction for a verified RGB + DSM pair."""
        job = db.get(ProcessingJob, job_id)
        if not job:
            raise NotFoundError(f"Job {job_id} not found.")
        ortho = db.get(ImageryAsset, job.asset_id)
        if not ortho:
            raise NotFoundError(f"Asset {job.asset_id} not found.")
        if ortho.asset_role != "orthomosaic":
            raise ValidationError("AI extraction can only be triggered for an orthomosaic asset.")
        if ortho.status != "ready" or not ortho.cog_verified or not ortho.cog_object_key:
            raise ConflictError("Orthomosaic must complete Stage 1 COG verification before running AI.")
        if ortho.dsm_status not in {"paired", "embedded"}:
            raise ConflictError(
                "Four-channel AI inference is blocked until a valid, aligned DSM is paired."
            )

        dsm_cog_key: Optional[str] = None
        if ortho.dsm_status == "paired":
            if not ortho.dsm_asset_id:
                raise ConflictError("Paired DSM reference is missing on the orthomosaic asset.")
            dsm = db.get(ImageryAsset, ortho.dsm_asset_id)
            if not dsm or dsm.status != "ready" or not dsm.cog_verified or not dsm.cog_object_key:
                raise ConflictError("Paired DSM asset is not ready or COG-verified yet.")
            dsm_cog_key = dsm.cog_object_key

        job.status = "AI_QUEUED"
        job.progress_percent = 0
        job.stage = "ai_queued"
        job.error_message = None
        job.enqueue_status = "pending"
        db.commit()

        try:
            task = celery_app.send_task(
                "app.workers.tasks.ai_inference_task.run_ai_extraction",
                kwargs={
                    "job_id": str(job.id),
                    "part_id": str(ortho.id),
                    "cog_key": ortho.cog_object_key,
                    "dsm_cog_key": dsm_cog_key,
                },
                queue="ml_onnx",
                ignore_result=True,
            )
            job.celery_task_id = task.id
            job.enqueue_status = "enqueued"
            job.enqueue_error = None
            db.commit()
            db.refresh(job)
        except Exception as exc:
            logger.exception("Failed to enqueue Stage 2 AI extraction", extra={"job_id": str(job.id)})
            job.status = "AI_ENQUEUE_FAILED"
            job.stage = "ai_enqueue_failed"
            job.enqueue_status = "failed"
            job.enqueue_error = str(exc)
            job.error_message = str(exc)
            db.commit()
            db.refresh(job)

        return UploadCompleteResponse(
            asset_id=ortho.id,
            job_id=job.id,
            status=job.status,
            raw_object_key=ortho.raw_object_key,
            enqueue_status=job.enqueue_status,
            idempotent_replay=False,
            message=(
                "Stage 2 AI extraction queued on ml_onnx worker."
                if job.enqueue_status == "enqueued"
                else f"Failed to enqueue AI extraction: {job.enqueue_error}"
            ),
        )
