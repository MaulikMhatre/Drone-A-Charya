from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field

ReconcileCategory = Literal[
    "all",
    "building",
    "road_centreline",
    "waterbody",
    "waterway",
    "cadastral_parcel",
]


class ReconciliationThresholds(BaseModel):
    building_match_iou: float = Field(default=0.50, ge=0.05, le=1.0)
    building_duplicate_iou: float = Field(default=0.85, ge=0.5, le=1.0)
    building_partial_iou: float = Field(default=0.15, ge=0.01, le=0.9)
    building_split_union_iou: float = Field(default=0.55, ge=0.1, le=1.0)
    building_split_max_rel_area_diff: float = Field(default=0.35, ge=0.05, le=0.95)
    building_search_buffer_m: float = Field(default=5.0, ge=0.1, le=100.0)
    building_ambiguous_margin: float = Field(default=0.10, ge=0.01, le=0.5)

    road_buffer_m: float = Field(default=3.0, ge=0.2, le=50.0)
    road_match_overlap_ratio: float = Field(default=0.50, ge=0.1, le=1.0)
    road_max_hausdorff_m: float = Field(default=8.0, ge=0.5, le=100.0)
    road_max_orientation_deg: float = Field(default=25.0, ge=1.0, le=90.0)
    road_endpoint_tolerance_m: float = Field(default=5.0, ge=0.2, le=50.0)

    waterbody_match_iou: float = Field(default=0.50, ge=0.05, le=1.0)
    waterbody_search_buffer_m: float = Field(default=10.0, ge=0.5, le=200.0)

    waterway_buffer_m: float = Field(default=5.0, ge=0.5, le=100.0)
    waterway_match_overlap_ratio: float = Field(default=0.50, ge=0.1, le=1.0)
    waterway_max_hausdorff_m: float = Field(default=12.0, ge=0.5, le=200.0)

    cadastral_area_diff_ratio: float = Field(default=0.15, ge=0.01, le=0.95)
    cadastral_boundary_disp_m: float = Field(default=1.5, ge=0.1, le=50.0)
    cadastral_overlap_min_sqm: float = Field(default=1.0, ge=0.01, le=1000.0)
    cadastral_gap_buffer_m: float = Field(default=2.0, ge=0.1, le=20.0)


class CreateReconciliationRunRequest(BaseModel):
    part_id: str = Field(..., min_length=1, max_length=128)
    feature_category: ReconcileCategory = "all"
    selected_reference_source_ids: Optional[List[UUID]] = None
    include_ai_features: bool = True
    include_unverified_crs: bool = False
    thresholds: Optional[ReconciliationThresholds] = None
    is_test_data: bool = False
    dispatch_async: bool = False


class ReconciliationRunResponse(BaseModel):
    id: UUID
    part_id: str
    feature_category: str
    status: str
    algorithm_version: str
    thresholds_used: Dict[str, Any] = Field(default_factory=dict)
    selected_reference_source_ids: List[str] = Field(default_factory=list)
    include_ai_features: bool
    include_unverified_crs: bool
    retry_of_run_id: Optional[UUID] = None
    statistics: Dict[str, Any] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)
    error_message: Optional[str] = None
    is_test_data: bool
    celery_task_id: Optional[str] = None
    created_by: str
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    updated_at: datetime


class ReconciliationResultFeatureResponse(BaseModel):
    id: UUID
    reference_feature_id: Optional[UUID] = None
    cadastral_feature_id: Optional[UUID] = None
    source_id: Optional[UUID] = None
    source_key: Optional[str] = None
    import_run_id: Optional[UUID] = None
    feature_role: str
    upstream_source: Optional[str] = None
    upstream_record_id: Optional[str] = None
    lineage_info: Dict[str, Any] = Field(default_factory=dict)


class ReconciliationResultResponse(BaseModel):
    id: UUID
    reconciliation_run_id: UUID
    part_id: str
    feature_category: str
    match_type: str
    discrepancy_type: str
    metrics: Dict[str, Any] = Field(default_factory=dict)
    evidence: Dict[str, Any] = Field(default_factory=dict)
    explanation: str
    uncertainty: Optional[str] = None
    review_status: str
    status_origin: Literal["automated_initial", "human_reviewed"] = "automated_initial"
    review_log_count: int = 0
    version: int = 1
    algorithm_version: str
    is_test_data: bool
    geometry: Optional[Dict[str, Any]] = None
    features: List[ReconciliationResultFeatureResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ReconciliationRunSummaryResponse(BaseModel):
    run_id: UUID
    part_id: str
    status: str
    feature_category: str
    algorithm_version: str
    total_results: int
    by_category: Dict[str, int]
    by_match_type: Dict[str, int]
    by_discrepancy_type: Dict[str, int]
    by_review_status: Dict[str, int]
    statistics: Dict[str, Any] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)


class ReconciliationLineageResponse(BaseModel):
    result_id: UUID
    part_id: str
    feature_category: str
    match_type: str
    discrepancy_type: str
    dataset_record_count: int
    distinct_upstream_count: int
    lineage_groups: List[Dict[str, Any]]
    source_independence_summary: str


ReviewAction = Literal["accept", "reject", "needs_more_evidence"]


class SubmitReviewDecisionRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    action: ReviewAction
    comment: Optional[str] = Field(default=None, max_length=2000)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=128)


class ReviewLogEntryResponse(BaseModel):
    id: UUID
    result_id: UUID
    reconciliation_run_id: UUID
    part_id: str
    previous_status: str
    new_status: str
    result_version: int
    reviewer_id: str
    reviewer_name: Optional[str] = None
    reviewer_email: Optional[str] = None
    comment: Optional[str] = None
    idempotency_key: Optional[str] = None
    created_at: datetime


class ReviewDecisionResponse(BaseModel):
    result: ReconciliationResultResponse
    review_log: ReviewLogEntryResponse
    idempotent_replay: bool = False


class ReviewSummaryResponse(BaseModel):
    part_id: Optional[str] = None
    total_findings: int
    pending: int
    accepted: int
    rejected: int
    needs_more_evidence: int
    by_category: Dict[str, int]
    by_discrepancy_type: Dict[str, int]
    by_source: Dict[str, int]
    ai_candidate_findings: int
    reference_only_findings: int
    available_parts: List[str] = Field(default_factory=list)
    available_sources: List[str] = Field(default_factory=list)


class ReviewQueueResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: List[ReconciliationResultResponse]


class ResultMapComparisonResponse(BaseModel):
    result_id: UUID
    part_id: str
    feature_category: str
    discrepancy_type: str
    result_geom: Optional[Dict[str, Any]] = None
    features: List[Dict[str, Any]] = Field(default_factory=list)
    bounds_wgs84: Optional[List[float]] = None


class PartSourceCompatibilityResponse(BaseModel):
    source_id: UUID
    source_key: str
    display_name: str
    category: str
    source_authority: str
    reference_aoi_part_id: Optional[str] = None
    intersecting_feature_count: int
    total_source_feature_count: int
    min_distance_m: Optional[float] = None
    is_spatially_compatible: bool
    match_method: str = "postgis_st_intersects"


class PartReconciliationContextResponse(BaseModel):
    part_id: str
    exists: bool
    is_legacy_aoi: bool = False
    asset_id: Optional[str] = None
    job_id: Optional[str] = None
    filename: Optional[str] = None
    crs: Optional[str] = None
    bounds_wgs84: Optional[List[float]] = None
    ai_feature_count: int = 0
    ai_feature_counts: Dict[str, int] = Field(default_factory=dict)
    linked_aoi_part_ids: List[str] = Field(default_factory=list)
    compatible_sources: List[PartSourceCompatibilityResponse] = Field(default_factory=list)
    incompatible_sources: List[PartSourceCompatibilityResponse] = Field(default_factory=list)
    run_count: int = 0
    latest_run: Optional[ReconciliationRunResponse] = None
    message: Optional[str] = None
