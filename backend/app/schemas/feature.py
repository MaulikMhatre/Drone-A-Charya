from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, Field


class TopologyFlagSchema(BaseModel):
    id: UUID
    flag_type: str
    severity: str
    overlap_area_sqm: float
    feature_b_id: Optional[UUID] = None
    resolved: bool
    source: str = "MACHINE"
    review_status: str = "OPEN"
    rule_code: Optional[str] = None
    is_active: bool = True
    review_note: Optional[str] = None
    created_at: datetime


class AuditLogSchema(BaseModel):
    id: UUID
    editor_id: str
    action: str
    feature_version: Optional[int] = None
    previous_attributes: Dict[str, Any] = {}
    new_attributes: Dict[str, Any] = {}
    reason: Optional[str] = None
    created_at: datetime


class FeatureDetailResponse(BaseModel):
    type: str = "Feature"
    id: UUID
    geometry: Dict[str, Any]
    properties: Dict[str, Any]
    topology_flags: List[TopologyFlagSchema] = []
    audit_logs: List[AuditLogSchema] = []
    neighbors: List[Dict[str, Any]] = []


class FeatureCreateRequest(BaseModel):
    part_id: str = Field(..., min_length=1, max_length=128)
    feature_type: str = Field(..., pattern="^(PARCEL|BUILDING|ROAD|WATER)$")
    geometry: Dict[str, Any]
    owner_name: Optional[str] = Field(default=None, max_length=256)
    survey_no: Optional[str] = Field(default=None, max_length=128)
    reason: Optional[str] = Field(default=None, max_length=512)


class TopologyValidateResponse(BaseModel):
    part_id: str
    job_id: Optional[str] = None
    queued: bool
    task_id: Optional[str] = None
    active_flag_count: int = 0
    active_flag_counts: Dict[str, int] = {}
    message: str


class FeaturePatchRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    geometry: Optional[Dict[str, Any]] = None
    owner_name: Optional[str] = Field(default=None, max_length=256)
    survey_no: Optional[str] = Field(default=None, max_length=128)
    feature_type: Optional[str] = Field(default=None, pattern="^(PARCEL|BUILDING|ROAD|WATER)$")
    reason: Optional[str] = Field(default=None, max_length=512)


class FeaturePatchResponse(BaseModel):
    id: UUID
    part_id: str
    geometry: Dict[str, Any]
    properties: Dict[str, Any]
    overlap_flag_count: int
    topology_flags: List[TopologyFlagSchema] = []
    audit_log_id: UUID


class FeatureDeleteRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    reason: Optional[str] = Field(default=None, max_length=512)


class FeatureDeleteResponse(BaseModel):
    id: UUID
    part_id: str
    deleted: bool
    audit_log_id: UUID
