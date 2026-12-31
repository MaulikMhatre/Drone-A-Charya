from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.security import (
    AuthenticatedUser,
    ensure_asset_uuid_access,
    require_uploader,
)
from app.db.session import get_db
from app.models.imagery_asset import ImageryAsset
from app.models.processing_job import ProcessingJob
from app.schemas.upload import (
    PairDsmRequest,
    PairDsmResponse,
    SignPartsRequest,
    SignPartsResponse,
    UploadAbortRequest,
    UploadAbortResponse,
    UploadCompleteRequest,
    UploadCompleteResponse,
    UploadInitRequest,
    UploadInitResponse,
)
from app.services.upload_service import UploadService

router = APIRouter(prefix="/uploads", tags=["uploads"])


def get_upload_service() -> UploadService:
    return UploadService()


def _parse_optional_uuid(val: Optional[str]) -> Optional[UUID]:
    if not val:
        return None
    try:
        return UUID(val)
    except ValueError:
        return None


def _ensure_asset_exists_and_allowed(db: Session, user: AuthenticatedUser, asset_id: UUID) -> ImageryAsset:
    asset = db.get(ImageryAsset, asset_id)
    if not asset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Asset {asset_id} not found.")
    ensure_asset_uuid_access(user, asset.id)
    return asset


@router.post("/init", response_model=UploadInitResponse)
def init_multipart_upload(
    payload: UploadInitRequest,
    user: AuthenticatedUser = Depends(require_uploader),
    db: Session = Depends(get_db),
    service: UploadService = Depends(get_upload_service),
) -> UploadInitResponse:
    if payload.source_asset_id is not None:
        _ensure_asset_exists_and_allowed(db, user, payload.source_asset_id)
    return service.init_upload(
        db,
        payload,
        organization_id=_parse_optional_uuid(user.organization_id),
        created_by_user_id=_parse_optional_uuid(user.user_id),
    )


@router.post("/sign-parts", response_model=SignPartsResponse)
def sign_upload_parts(
    payload: SignPartsRequest,
    user: AuthenticatedUser = Depends(require_uploader),
    db: Session = Depends(get_db),
    service: UploadService = Depends(get_upload_service),
) -> SignPartsResponse:
    _ensure_asset_exists_and_allowed(db, user, payload.asset_id)
    return service.sign_parts(db, payload)


@router.post("/complete", response_model=UploadCompleteResponse)
def complete_multipart_upload(
    payload: UploadCompleteRequest,
    user: AuthenticatedUser = Depends(require_uploader),
    db: Session = Depends(get_db),
    service: UploadService = Depends(get_upload_service),
) -> UploadCompleteResponse:
    _ensure_asset_exists_and_allowed(db, user, payload.asset_id)
    return service.complete_upload(db, payload)


@router.post("/abort", response_model=UploadAbortResponse)
def abort_multipart_upload(
    payload: UploadAbortRequest,
    user: AuthenticatedUser = Depends(require_uploader),
    db: Session = Depends(get_db),
    service: UploadService = Depends(get_upload_service),
) -> UploadAbortResponse:
    _ensure_asset_exists_and_allowed(db, user, payload.asset_id)
    return service.abort_upload(db, payload)


@router.post("/jobs/{job_id}/retry-enqueue", response_model=UploadCompleteResponse)
def retry_cog_job_enqueue(
    job_id: UUID,
    user: AuthenticatedUser = Depends(require_uploader),
    db: Session = Depends(get_db),
    service: UploadService = Depends(get_upload_service),
) -> UploadCompleteResponse:
    job = db.get(ProcessingJob, job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found.")
    ensure_asset_uuid_access(user, job.asset_id)
    return service.retry_enqueue(db, job_id)


@router.post("/pair-dsm", response_model=PairDsmResponse)
def pair_dsm_to_orthomosaic(
    payload: PairDsmRequest,
    user: AuthenticatedUser = Depends(require_uploader),
    db: Session = Depends(get_db),
    service: UploadService = Depends(get_upload_service),
) -> PairDsmResponse:
    _ensure_asset_exists_and_allowed(db, user, payload.ortho_asset_id)
    _ensure_asset_exists_and_allowed(db, user, payload.dsm_asset_id)
    return service.pair_dsm(db, payload)


@router.post("/jobs/{job_id}/run-ai", response_model=UploadCompleteResponse)
def trigger_ai_extraction(
    job_id: UUID,
    user: AuthenticatedUser = Depends(require_uploader),
    db: Session = Depends(get_db),
    service: UploadService = Depends(get_upload_service),
) -> UploadCompleteResponse:
    job = db.get(ProcessingJob, job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found.")
    ensure_asset_uuid_access(user, job.asset_id)
    return service.run_ai_for_job(db, job_id)
