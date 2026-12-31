from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.core.security import AuthenticatedUser, ensure_part_access, get_current_user, require_publisher
from app.schemas.reference import (
    ReferenceFeatureResponse,
    ReferenceImportRunResponse,
    ReferenceLineageSummaryResponse,
    ReferenceSourceResponse,
    RegisterReferenceSourceRequest,
    TriggerReferenceImportRequest,
)
from app.services.reference_service import ReferenceService

router = APIRouter(prefix="/references", tags=["references"])


def get_reference_service() -> ReferenceService:
    return ReferenceService()


@router.post("/sources", response_model=ReferenceSourceResponse)
def register_reference_source(
    payload: RegisterReferenceSourceRequest,
    user: AuthenticatedUser = Depends(require_publisher),
    service: ReferenceService = Depends(get_reference_service),
) -> ReferenceSourceResponse:
    return service.register_source(payload, user)


@router.get("/sources", response_model=List[ReferenceSourceResponse])
def list_reference_sources(
    include_test: bool = Query(default=False),
    _: AuthenticatedUser = Depends(get_current_user),
    service: ReferenceService = Depends(get_reference_service),
) -> List[ReferenceSourceResponse]:
    return service.list_sources(include_test=include_test)


@router.get("/sources/{source_id}", response_model=ReferenceSourceResponse)
def get_reference_source(
    source_id: UUID,
    _: AuthenticatedUser = Depends(get_current_user),
    service: ReferenceService = Depends(get_reference_service),
) -> ReferenceSourceResponse:
    return service.get_source(source_id)


@router.post("/sources/{source_id}/import", response_model=ReferenceImportRunResponse)
def trigger_reference_import(
    source_id: UUID,
    payload: TriggerReferenceImportRequest,
    user: AuthenticatedUser = Depends(require_publisher),
    service: ReferenceService = Depends(get_reference_service),
) -> ReferenceImportRunResponse:
    if payload.part_id:
        ensure_part_access(user, payload.part_id)
    return service.trigger_import(source_id, payload, user)


@router.get("/imports/{run_id}", response_model=ReferenceImportRunResponse)
def get_reference_import_run(
    run_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReferenceService = Depends(get_reference_service),
) -> ReferenceImportRunResponse:
    run = service.get_import_run(run_id)
    if run.part_id:
        ensure_part_access(user, run.part_id)
    return run


@router.get("/features", response_model=List[ReferenceFeatureResponse])
def list_reference_features(
    part_id: Optional[str] = Query(default=None),
    source_id: Optional[UUID] = Query(default=None),
    category: Optional[str] = Query(default=None),
    bbox: Optional[str] = Query(default=None, description="west,south,east,north"),
    possible_tile_clipping: Optional[bool] = Query(default=None),
    include_test: bool = Query(default=False),
    include_geometry: bool = Query(default=True),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReferenceService = Depends(get_reference_service),
) -> List[ReferenceFeatureResponse]:
    if part_id:
        ensure_part_access(user, part_id)
    bbox_list = [float(x) for x in bbox.split(",")] if bbox else None
    return service.list_features(
        part_id=part_id,
        source_id=source_id,
        category=category,
        bbox_wgs84=bbox_list,
        possible_tile_clipping=possible_tile_clipping,
        include_test=include_test,
        include_geometry=include_geometry,
        limit=limit,
        offset=offset,
    )


@router.get("/lineage-summary", response_model=ReferenceLineageSummaryResponse)
def get_reference_lineage_summary(
    part_id: Optional[str] = Query(default=None),
    include_test: bool = Query(default=False),
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReferenceService = Depends(get_reference_service),
) -> ReferenceLineageSummaryResponse:
    if part_id:
        ensure_part_access(user, part_id)
    return service.get_lineage_summary(part_id=part_id, include_test=include_test)
