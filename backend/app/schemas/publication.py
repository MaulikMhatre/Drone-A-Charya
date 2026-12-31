from datetime import datetime
from typing import Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, Field


PUBLIC_DISCLAIMER = (
    "Published candidate cadastral layers are machine-assisted review outputs "
    "and do not constitute legal ownership records or legally surveyed boundaries."
)


class CreatePublicationRequest(BaseModel):
    min_zoom: Optional[int] = Field(default=None, ge=0, le=22)
    max_zoom: Optional[int] = Field(default=None, ge=0, le=22)
    include_public_flags: bool = Field(default=False)
    allow_ai_draft: bool = Field(default=False)
    notes: Optional[str] = Field(default=None, max_length=1024)


class RollbackPublicationRequest(BaseModel):
    target_publication_id: UUID
    reason: Optional[str] = Field(default=None, max_length=1024)


class PublicPublicationVersionResponse(BaseModel):
    """Strictly non-PII public metadata for an available PMTiles archive."""

    id: UUID
    part_id: str
    version_number: int
    is_current: bool
    feature_count: int
    feature_counts: Dict[str, int] = {}
    tile_count: int
    min_zoom: int
    max_zoom: int
    bounds_wgs84: Optional[List[float]] = None
    archive_size_bytes: Optional[int] = None
    archive_sha256: Optional[str] = None
    include_public_flags: bool = False
    public_flag_count: int = 0
    pmtiles_url: Optional[str] = None
    published_at: Optional[datetime] = None
    disclaimer: str = PUBLIC_DISCLAIMER


class PublicationVersionResponse(BaseModel):
    """Privileged publication lifecycle record (authenticated & scope-checked)."""

    id: UUID
    part_id: str
    version_number: int
    status: str
    is_current: bool
    previous_publication_id: Optional[UUID] = None
    rollback_of_publication_id: Optional[UUID] = None
    source_snapshot_hash: Optional[str] = None
    feature_count: int
    feature_counts: Dict[str, int] = {}
    tile_count: int
    min_zoom: int
    max_zoom: int
    bounds_wgs84: Optional[List[float]] = None
    archive_bucket: Optional[str] = None
    archive_object_key: Optional[str] = None
    archive_size_bytes: Optional[int] = None
    archive_sha256: Optional[str] = None
    archive_verified: bool
    packager_engine: Optional[str] = None
    blocking_flag_count: int = 0
    include_public_flags: bool = False
    public_flag_count: int = 0
    pmtiles_url: Optional[str] = None
    notes: Optional[str] = None
    error_message: Optional[str] = None
    created_by: str
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None
    published_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
