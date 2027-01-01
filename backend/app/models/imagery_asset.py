import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from geoalchemy2 import Geometry
from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class ImageryAsset(Base):
    __tablename__ = "imagery_assets"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False, default="image/tiff")
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    actual_size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)

    asset_role: Mapped[str] = mapped_column(String(32), nullable=False, default="orthomosaic")
    organization_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    source_asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("imagery_assets.id", ondelete="SET NULL"), nullable=True, index=True
    )
    dsm_asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("imagery_assets.id", ondelete="SET NULL"), nullable=True, index=True
    )
    dsm_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")

    raw_bucket: Mapped[str] = mapped_column(String(128), nullable=False)
    raw_object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    raw_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    raw_etag: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    cog_bucket: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    cog_object_key: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    cog_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    cog_size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    cog_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    has_overviews: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_tiled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    upload_id: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="uploading", index=True)
    validation_status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", index=True)
    validation_report_json: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    crs: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    width: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    height: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    band_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    dtype: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    gsd_x: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    gsd_y: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    nodata: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    band_descriptions: Mapped[List[Optional[str]]] = mapped_column(JSONB, nullable=False, default=list)
    color_interp: Mapped[List[str]] = mapped_column(JSONB, nullable=False, default=list)

    footprint: Mapped[Optional[Any]] = mapped_column(
        Geometry(geometry_type="POLYGON", srid=4326, spatial_index=True),
        nullable=True,
    )
    metadata_json: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    jobs: Mapped[List["ProcessingJob"]] = relationship(
        back_populates="asset", cascade="all, delete-orphan"
    )
