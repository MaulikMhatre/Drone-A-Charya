import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from geoalchemy2 import Geometry
from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    part_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    feature_category: Mapped[str] = mapped_column(String(48), nullable=False)
    status: Mapped[str] = mapped_column(String(48), nullable=False, default="pending")
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False, default="reconcile_v1.0")
    thresholds_used: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    selected_reference_source_ids: Mapped[List[str]] = mapped_column(JSONB, nullable=False, default=list)
    include_ai_features: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    include_unverified_crs: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    retry_of_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reconciliation_runs.id", ondelete="SET NULL"), nullable=True
    )
    statistics: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    warnings: Mapped[List[str]] = mapped_column(JSONB, nullable=False, default=list)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_test_data: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    celery_task_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    results: Mapped[List["ReconciliationResult"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class ReconciliationResult(Base):
    __tablename__ = "reconciliation_results"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reconciliation_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reconciliation_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    part_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    feature_category: Mapped[str] = mapped_column(String(48), nullable=False)
    match_type: Mapped[str] = mapped_column(String(48), nullable=False)
    discrepancy_type: Mapped[str] = mapped_column(String(64), nullable=False)
    metrics: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    evidence: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    uncertainty: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    review_status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    result_geom: Mapped[Optional[Any]] = mapped_column(
        Geometry(geometry_type="GEOMETRY", srid=4326, spatial_index=True), nullable=True
    )
    is_test_data: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False, default="reconcile_v1.0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    run: Mapped["ReconciliationRun"] = relationship(back_populates="results")
    feature_links: Mapped[List["ReconciliationResultFeature"]] = relationship(
        back_populates="result", cascade="all, delete-orphan"
    )


class ReconciliationResultFeature(Base):
    __tablename__ = "reconciliation_result_features"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    result_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reconciliation_results.id", ondelete="CASCADE"), nullable=False, index=True
    )
    reference_feature_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reference_features.id", ondelete="SET NULL"), nullable=True
    )
    cadastral_feature_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("cadastral_features.id", ondelete="SET NULL"), nullable=True
    )
    source_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reference_sources.id", ondelete="SET NULL"), nullable=True
    )
    import_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reference_import_runs.id", ondelete="SET NULL"), nullable=True
    )
    feature_role: Mapped[str] = mapped_column(String(48), nullable=False)
    upstream_source: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    upstream_record_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    lineage_info: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    result: Mapped["ReconciliationResult"] = relationship(back_populates="feature_links")
