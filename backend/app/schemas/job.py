from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class AssetSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    filename: str
    file_size_bytes: int
    actual_size_bytes: Optional[int] = None
    asset_role: str = "orthomosaic"
    dsm_asset_id: Optional[UUID] = None
    dsm_status: str = "unknown"
    dsm_filename: Optional[str] = None
    dsm_crs: Optional[str] = None
    dsm_gsd_x: Optional[float] = None
    dsm_gsd_y: Optional[float] = None
    dsm_cog_object_key: Optional[str] = None
    dsm_titiler_tile_url: Optional[str] = None
    dsm_stats: Optional[Dict[str, Any]] = None
    status: str
    validation_status: str = "pending"
    validation_report_json: Dict[str, Any] = {}
    raw_sha256: Optional[str] = None
    cog_bucket: Optional[str] = None
    cog_object_key: Optional[str] = None
    cog_sha256: Optional[str] = None
    cog_verified: bool = False
    has_overviews: bool = False
    is_tiled: bool = False
    crs: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    band_count: Optional[int] = None
    dtype: Optional[str] = None
    gsd_x: Optional[float] = None
    gsd_y: Optional[float] = None
    nodata: Optional[float] = None
    bounds_wgs84: Optional[List[float]] = None
    titiler_tile_url: Optional[str] = None
    titiler_cog_url: Optional[str] = None
    metadata_json: Dict[str, Any] = {}


class JobStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    asset_id: UUID
    job_type: str
    celery_task_id: Optional[str] = None
    status: str
    progress_percent: int
    stage: str
    attempt_count: int = 0
    enqueue_status: str = "enqueued"
    enqueue_error: Optional[str] = None
    error_message: Optional[str] = None
    result_json: Dict[str, Any] = {}
    feature_count: int = 0
    feature_counts: Dict[str, int] = {}
    topology_flag_count: int = 0
    topology_flag_counts: Dict[str, int] = {}
    martin_tile_url: Optional[str] = None
    martin_flags_url: Optional[str] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    asset: Optional[AssetSummary] = None
