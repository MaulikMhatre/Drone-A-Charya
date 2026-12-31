from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field

SourceCategory = Literal[
    "cadastral_parcel",
    "building",
    "road_centreline",
    "road_surface",
    "road_row",
    "waterbody",
    "waterway",
    "land_cover",
    "admin_boundary",
]
SourceFormat = Literal["pmtiles", "geojson", "geopackage", "geoparquet"]
SourceAuthority = Literal[
    "official_statutory",
    "official_admin",
    "external_community",
    "external_ml",
    "demo_fixture",
    "ai_prediction",
    "unknown",
]
PositionalAccuracyClass = Literal[
    "survey_grade",
    "uav_cm",
    "satellite_submeter",
    "generalized_admin",
    "unverified",
    "unknown",
]
RecordPurpose = Literal["persistent_reference", "integration_test"]


class RegisterReferenceSourceRequest(BaseModel):
    source_key: str = Field(..., min_length=2, max_length=128, pattern=r"^[a-zA-Z0-9._-]+$")
    display_name: str = Field(..., min_length=2, max_length=256)
    category: SourceCategory
    format: SourceFormat
    source_uri: str = Field(..., min_length=1, max_length=2048)
    dataset_version: Optional[str] = Field(default=None, max_length=128)

    # Separate evidence dimensions — intentionally no combined reliability score
    source_authority: SourceAuthority = "unknown"
    positional_accuracy_class: PositionalAccuracyClass = "unknown"
    publication_date: Optional[date] = None
    data_epoch_start: Optional[date] = None
    data_epoch_end: Optional[date] = None
    freshness_notes: Optional[str] = Field(default=None, max_length=1024)
    upstream_lineage: str = Field(default="unknown", max_length=128)

    license: Optional[str] = Field(default=None, max_length=512)
    attribution: Optional[str] = Field(default=None, max_length=1024)
    declared_crs: Optional[str] = Field(default=None, max_length=128)
    record_purpose: RecordPurpose = "persistent_reference"
    is_test_data: bool = False
    metadata_json: Dict[str, Any] = Field(default_factory=dict)


class ReferenceSourceResponse(BaseModel):
    id: UUID
    source_key: str
    display_name: str
    category: str
    format: str
    source_uri: str
    source_sha256: Optional[str] = None
    dataset_version: Optional[str] = None
    source_authority: str
    positional_accuracy_class: str
    publication_date: Optional[date] = None
    data_epoch_start: Optional[date] = None
    data_epoch_end: Optional[date] = None
    freshness_notes: Optional[str] = None
    geometry_quality_status: str
    upstream_lineage: str
    license: Optional[str] = None
    attribution: Optional[str] = None
    declared_crs: Optional[str] = None
    coverage_bounds_wgs84: Optional[List[float]] = None
    native_min_zoom: Optional[int] = None
    native_max_zoom: Optional[int] = None
    validation_status: str
    record_purpose: str
    is_test_data: bool
    metadata_json: Dict[str, Any] = Field(default_factory=dict)
    created_by: str
    created_at: datetime
    updated_at: datetime


class TriggerReferenceImportRequest(BaseModel):
    part_id: Optional[str] = Field(default=None, max_length=128)
    bbox_wgs84: Optional[List[float]] = Field(
        default=None, min_length=4, max_length=4, description="[west, south, east, north]"
    )
    extraction_zoom: Optional[int] = Field(default=None, ge=0, le=22)
    include_layers: Optional[List[str]] = None
    exclude_layers: Optional[List[str]] = None
    allow_undeclared_wgs84: bool = False
    allow_fixture_or_ai: bool = False
    filter_to_bbox: bool = True
    is_test_data: Optional[bool] = None
    dispatch_async: bool = False


class ReferenceImportRunResponse(BaseModel):
    id: UUID
    source_id: UUID
    source_key: Optional[str] = None
    part_id: Optional[str] = None
    extraction_zoom: Optional[int] = None
    extraction_method: str
    layer_filter_json: Dict[str, Any] = Field(default_factory=dict)
    status: str
    coverage_status: str
    authoritative_completeness: str
    completeness_notes: Optional[str] = None
    source_sha256_before: Optional[str] = None
    source_sha256_after: Optional[str] = None
    tiles_checked: int
    tiles_with_data: int
    features_read: int
    features_imported: int
    features_skipped_duplicate: int
    features_skipped_invalid: int
    features_skipped_filtered: int
    features_skipped_outside_aoi: int
    possible_clipping_count: int
    generalized_count: int
    lineage_breakdown_json: Dict[str, Any] = Field(default_factory=dict)
    warnings_json: List[str] = Field(default_factory=list)
    error_message: Optional[str] = None
    is_test_data: bool
    celery_task_id: Optional[str] = None
    created_by: str
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class ReferenceFeatureResponse(BaseModel):
    id: UUID
    source_id: UUID
    source_key: Optional[str] = None
    import_run_id: UUID
    part_id: Optional[str] = None
    source_feature_id: Optional[str] = None
    feature_fingerprint: str
    category: str
    upstream_source: str
    upstream_record_id: Optional[str] = None
    source_layer: Optional[str] = None
    original_crs: Optional[str] = None
    crs_declared_missing: bool
    geom_type: str
    is_valid: bool
    validation_reason: Optional[str] = None
    extraction_zoom: Optional[int] = None
    tile_zxy: Optional[str] = None
    tile_extent: Optional[int] = None
    possible_tile_clipping: bool
    clipping_note: Optional[str] = None
    is_generalized: bool
    tile_completeness_status: str
    authoritative_completeness: str
    completeness_notes: Optional[str] = None
    source_date: Optional[date] = None
    metric_crs: Optional[str] = None
    area_sqm: Optional[float] = None
    length_m: Optional[float] = None
    perimeter_m: Optional[float] = None
    is_test_data: bool
    geometry: Optional[Dict[str, Any]] = None
    properties: Dict[str, Any] = Field(default_factory=dict)


class ReferenceLineageSummaryResponse(BaseModel):
    part_id: Optional[str] = None
    sources: List[Dict[str, Any]]
    upstream_counts: Dict[str, int]
    cross_source_duplicates: List[Dict[str, Any]]
