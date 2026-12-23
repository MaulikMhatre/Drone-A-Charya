import uuid
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from geoalchemy2 import Geometry
from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class ReferenceSource(Base):
    __tablename__ = "reference_sources"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(256), nullable=False)
    category: Mapped[str] = mapped_column(String(48), nullable=False)
    format: Mapped[str] = mapped_column(String(32), nullable=False)
    source_uri: Mapped[str] = mapped_column(Text, nullable=False)
    source_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    dataset_version: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    # Separate, non-aggregated evidence dimensions (no arbitrary combined score)
    source_authority: Mapped[str] = mapped_column(String(48), nullable=False, default="unknown")
    positional_accuracy_class: Mapped[str] = mapped_column(String(48), nullable=False, default="unknown")
    publication_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    data_epoch_start: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    data_epoch_end: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    freshness_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    geometry_quality_status: Mapped[str] = mapped_column(String(48), nullable=False, default="pending")
    upstream_lineage: Mapped[str] = mapped_column(String(128), nullable=False, default="unknown")

    license: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attribution: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    declared_crs: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    coverage_bounds: Mapped[Optional[Any]] = mapped_column(
        Geometry(geometry_type="POLYGON", srid=4326, spatial_index=True), nullable=True
    )
    native_min_zoom: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    native_max_zoom: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    validation_status: Mapped[str] = mapped_column(String(48), nullable=False, default="registered")
    record_purpose: Mapped[str] = mapped_column(String(32), nullable=False, default="persistent_reference")
    is_test_data: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    metadata_json: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    import_runs: Mapped[List["ReferenceImportRun"]] = relationship(
        back_populates="source", cascade="all, delete-orphan"
    )


class ReferenceImportRun(Base):
    __tablename__ = "reference_import_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reference_sources.id", ondelete="CASCADE"), nullable=False, index=True
    )
    part_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True, index=True)
    target_bbox: Mapped[Optional[Any]] = mapped_column(Geometry(geometry_type="POLYGON", srid=4326), nullable=True)
    extraction_zoom: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    extraction_method: Mapped[str] = mapped_column(String(48), nullable=False)
    layer_filter_json: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    status: Mapped[str] = mapped_column(String(48), nullable=False, default="queued")
    coverage_status: Mapped[str] = mapped_column(String(48), nullable=False, default="unknown")
    authoritative_completeness: Mapped[str] = mapped_column(String(48), nullable=False, default="unknown")
    completeness_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    source_sha256_before: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source_sha256_after: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    tiles_checked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tiles_with_data: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    features_read: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    features_imported: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    features_skipped_duplicate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    features_skipped_invalid: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    features_skipped_filtered: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    features_skipped_outside_aoi: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    possible_clipping_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    generalized_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    lineage_breakdown_json: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    warnings_json: Mapped[List[str]] = mapped_column(JSONB, nullable=False, default=list)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    is_test_data: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    celery_task_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    source: Mapped["ReferenceSource"] = relationship(back_populates="import_runs")


class ReferenceFeature(Base):
    __tablename__ = "reference_features"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reference_sources.id", ondelete="CASCADE"), nullable=False, index=True
    )
    import_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reference_import_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    part_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True, index=True)

    source_feature_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    feature_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(48), nullable=False, index=True)

    upstream_source: Mapped[str] = mapped_column(String(128), nullable=False, default="unknown")
    upstream_record_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_layer: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    original_crs: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    crs_declared_missing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    original_geom_geojson: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False)
    original_properties: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    normalized_geom: Mapped[Any] = mapped_column(
        Geometry(geometry_type="GEOMETRY", srid=4326, spatial_index=True), nullable=False
    )
    geom_type: Mapped[str] = mapped_column(String(32), nullable=False)
    is_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    validation_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    extraction_zoom: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    tile_zxy: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    tile_extent: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    possible_tile_clipping: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    clipping_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_generalized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    tile_completeness_status: Mapped[str] = mapped_column(String(48), nullable=False, default="unknown")
    authoritative_completeness: Mapped[str] = mapped_column(String(48), nullable=False, default="unverified")
    completeness_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    source_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    metric_crs: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    area_sqm: Mapped[Optional[float]] = mapped_column(Numeric(14, 3), nullable=True)
    length_m: Mapped[Optional[float]] = mapped_column(Numeric(14, 3), nullable=True)
    perimeter_m: Mapped[Optional[float]] = mapped_column(Numeric(14, 3), nullable=True)

    is_test_data: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
