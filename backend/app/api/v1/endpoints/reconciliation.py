from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.core.security import (
    AuthenticatedUser,
    ensure_part_access,
    get_current_user,
    require_editor,
    require_publisher,
)
from app.schemas.reconciliation import (
    CreateReconciliationRunRequest,
    PartReconciliationContextResponse,
    ReconciliationLineageResponse,
    ReconciliationResultResponse,
    ReconciliationRunResponse,
    ReconciliationRunSummaryResponse,
    ResultMapComparisonResponse,
    ReviewDecisionResponse,
    ReviewLogEntryResponse,
    ReviewQueueResponse,
    ReviewSummaryResponse,
    SubmitReviewDecisionRequest,
)
from app.services.reconciliation_service import ReconciliationService

router = APIRouter(prefix="/reconciliation", tags=["reconciliation"])


def get_reconciliation_service() -> ReconciliationService:
    return ReconciliationService()


@router.get("/parts/{part_id}/context", response_model=PartReconciliationContextResponse)
def get_part_reconciliation_context(
    part_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> PartReconciliationContextResponse:
    ensure_part_access(user, part_id)
    return service.get_part_context(part_id)


@router.post("/runs", response_model=ReconciliationRunResponse)
def create_reconciliation_run(
    payload: CreateReconciliationRunRequest,
    user: AuthenticatedUser = Depends(require_publisher),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ReconciliationRunResponse:
    ensure_part_access(user, payload.part_id)
    return service.create_run(payload, user)


@router.get("/runs", response_model=List[ReconciliationRunResponse])
def list_reconciliation_runs(
    part_id: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    include_test: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> List[ReconciliationRunResponse]:
    if part_id:
        ensure_part_access(user, part_id)
    return service.list_runs(
        part_id=part_id,
        allowed_part_ids=user.allowed_part_ids,
        category=category,
        status=status,
        include_test=include_test,
        limit=limit,
        offset=offset,
    )


@router.get("/runs/{run_id}", response_model=ReconciliationRunResponse)
def get_reconciliation_run(
    run_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ReconciliationRunResponse:
    run = service.get_run(run_id)
    ensure_part_access(user, run.part_id)
    return run


@router.post("/runs/{run_id}/retry", response_model=ReconciliationRunResponse)
def retry_reconciliation_run(
    run_id: UUID,
    user: AuthenticatedUser = Depends(require_publisher),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ReconciliationRunResponse:
    run = service.get_run(run_id)
    ensure_part_access(user, run.part_id)
    return service.retry_run(run_id, user)


@router.get("/runs/{run_id}/results", response_model=List[ReconciliationResultResponse])
def list_reconciliation_run_results(
    run_id: UUID,
    category: Optional[str] = Query(default=None),
    match_type: Optional[str] = Query(default=None),
    discrepancy_type: Optional[str] = Query(default=None),
    review_status: Optional[str] = Query(default=None),
    include_geometry: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> List[ReconciliationResultResponse]:
    run = service.get_run(run_id)
    ensure_part_access(user, run.part_id)
    return service.list_run_results(
        run_id,
        category=category,
        match_type=match_type,
        discrepancy_type=discrepancy_type,
        review_status=review_status,
        include_geometry=include_geometry,
        limit=limit,
        offset=offset,
    )


@router.get("/results/{result_id}", response_model=ReconciliationResultResponse)
def get_reconciliation_result(
    result_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ReconciliationResultResponse:
    res = service.get_result(result_id)
    ensure_part_access(user, res.part_id)
    return res


@router.get("/runs/{run_id}/summary", response_model=ReconciliationRunSummaryResponse)
def get_reconciliation_run_summary(
    run_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ReconciliationRunSummaryResponse:
    run = service.get_run(run_id)
    ensure_part_access(user, run.part_id)
    return service.get_run_summary(run_id)


@router.get("/results/{result_id}/lineage", response_model=ReconciliationLineageResponse)
def get_reconciliation_result_lineage(
    result_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ReconciliationLineageResponse:
    res = service.get_result(result_id)
    ensure_part_access(user, res.part_id)
    return service.get_result_lineage(result_id)


# --- Phase 3: Human-in-the-Loop Verification Endpoints ---

@router.get("/review/summary", response_model=ReviewSummaryResponse)
def get_review_summary(
    part_id: Optional[str] = Query(default=None),
    include_test: bool = Query(default=False),
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ReviewSummaryResponse:
    if part_id:
        ensure_part_access(user, part_id)
    return service.get_review_summary(
        part_id=part_id,
        allowed_part_ids=user.allowed_part_ids,
        include_test=include_test,
    )


@router.get("/review/queue", response_model=ReviewQueueResponse)
def get_review_queue(
    part_id: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    discrepancy_type: Optional[str] = Query(default=None),
    review_status: Optional[str] = Query(default=None),
    source_key: Optional[str] = Query(default=None),
    has_uncertainty: Optional[bool] = Query(default=None),
    include_test: bool = Query(default=False),
    include_geometry: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ReviewQueueResponse:
    if part_id:
        ensure_part_access(user, part_id)
    return service.get_review_queue(
        part_id=part_id,
        allowed_part_ids=user.allowed_part_ids,
        category=category,
        discrepancy_type=discrepancy_type,
        review_status=review_status,
        source_key=source_key,
        has_uncertainty=has_uncertainty,
        include_test=include_test,
        include_geometry=include_geometry,
        limit=limit,
        offset=offset,
    )


@router.post("/results/{result_id}/review", response_model=ReviewDecisionResponse)
def submit_review_decision(
    result_id: UUID,
    payload: SubmitReviewDecisionRequest,
    user: AuthenticatedUser = Depends(require_publisher),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ReviewDecisionResponse:
    res = service.get_result(result_id)
    ensure_part_access(user, res.part_id)
    return service.submit_review_decision(result_id, payload, user)


@router.get("/results/{result_id}/review-history", response_model=List[ReviewLogEntryResponse])
def get_review_history(
    result_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> List[ReviewLogEntryResponse]:
    res = service.get_result(result_id)
    ensure_part_access(user, res.part_id)
    return service.get_review_history(result_id)


@router.get("/results/{result_id}/map-comparison", response_model=ResultMapComparisonResponse)
def get_result_map_comparison(
    result_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReconciliationService = Depends(get_reconciliation_service),
) -> ResultMapComparisonResponse:
    res = service.get_result(result_id)
    ensure_part_access(user, res.part_id)
    return service.get_result_map_comparison(result_id)
