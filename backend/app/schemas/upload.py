import re
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


ALLOWED_EXTENSIONS = (".tif", ".tiff")
AssetRole = Literal["orthomosaic", "dsm", "dtm"]
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _validate_optional_sha256(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = value.strip().lower()
    if not _SHA256_RE.match(normalized):
        raise ValueError("expected_sha256 must be a 64-character hexadecimal SHA-256 digest.")
    return normalized


class UploadInitRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=512)
    file_size_bytes: int = Field(..., gt=0)
    content_type: str = Field(default="image/tiff", max_length=128)
    asset_role: AssetRole = Field(default="orthomosaic")
    expected_sha256: Optional[str] = Field(default=None)
    source_asset_id: Optional[UUID] = Field(default=None)

    @field_validator("filename")
    @classmethod
    def validate_tiff_extension(cls, value: str) -> str:
        lower = value.strip().lower()
        if not lower.endswith(ALLOWED_EXTENSIONS):
            raise ValueError("Only .tif and .tiff GeoTIFF files are supported.")
        return value.strip()

    @field_validator("expected_sha256")
    @classmethod
    def validate_sha256(cls, value: Optional[str]) -> Optional[str]:
        return _validate_optional_sha256(value)


class UploadInitResponse(BaseModel):
    asset_id: UUID
    upload_id: str
    object_key: str
    bucket: str
    part_size_bytes: int
    total_parts: int
    expires_in_seconds: int


class SignPartsRequest(BaseModel):
    asset_id: UUID
    upload_id: str = Field(..., min_length=1)
    part_numbers: List[int] = Field(..., min_length=1, max_length=200)

    @field_validator("part_numbers")
    @classmethod
    def validate_part_numbers(cls, values: List[int]) -> List[int]:
        if any(part < 1 or part > 10000 for part in values):
            raise ValueError("Part numbers must be between 1 and 10000.")
        return sorted(set(values))


class PresignedPart(BaseModel):
    part_number: int
    url: str


class SignPartsResponse(BaseModel):
    asset_id: UUID
    upload_id: str
    parts: List[PresignedPart]


class CompletedPart(BaseModel):
    part_number: int = Field(..., ge=1, le=10000)
    etag: str = Field(..., min_length=1)


class UploadCompleteRequest(BaseModel):
    asset_id: UUID
    upload_id: str = Field(..., min_length=1)
    parts: List[CompletedPart] = Field(..., min_length=1)
    expected_sha256: Optional[str] = Field(default=None)

    @field_validator("parts")
    @classmethod
    def validate_unique_parts(cls, values: List[CompletedPart]) -> List[CompletedPart]:
        numbers = [p.part_number for p in values]
        if len(numbers) != len(set(numbers)):
            raise ValueError("Duplicate part numbers are not allowed.")
        return sorted(values, key=lambda p: p.part_number)

    @field_validator("expected_sha256")
    @classmethod
    def validate_sha256(cls, value: Optional[str]) -> Optional[str]:
        return _validate_optional_sha256(value)


class UploadCompleteResponse(BaseModel):
    asset_id: UUID
    job_id: UUID
    status: str
    raw_object_key: str
    enqueue_status: str = "enqueued"
    idempotent_replay: bool = False
    message: Optional[str] = None


class UploadAbortRequest(BaseModel):
    asset_id: UUID
    upload_id: str = Field(..., min_length=1)
    reason: Optional[str] = Field(default=None, max_length=512)


class UploadAbortResponse(BaseModel):
    asset_id: UUID
    status: str
    aborted_remote_upload: bool
    message: str


class PairDsmRequest(BaseModel):
    ortho_asset_id: UUID
    dsm_asset_id: UUID


class PairDsmResponse(BaseModel):
    ortho_asset_id: UUID
    dsm_asset_id: UUID
    dsm_status: str
    alignment: Dict[str, Any] = {}
    message: str
