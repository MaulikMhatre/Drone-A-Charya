"""Authorized investigation report exports (PDF, CSV, full-part GeoJSON)."""

import json
import re

from fastapi import APIRouter, Depends, Response

from app.core.security import AuthenticatedUser, ensure_part_access, get_current_user
from app.services.report_service import ReportService

router = APIRouter(prefix="/reports", tags=["reports"])


def get_report_service() -> ReportService:
    return ReportService()


def _safe_filename(part_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", part_id)[:64] or "part"


@router.get("/parts/{part_id}/pdf")
def export_part_pdf(
    part_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReportService = Depends(get_report_service),
) -> Response:
    ensure_part_access(user, part_id)
    pdf_bytes = service.generate_pdf(part_id, user)
    fname = f"investigation_{_safe_filename(part_id)}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/parts/{part_id}/csv")
def export_part_csv(
    part_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReportService = Depends(get_report_service),
) -> Response:
    ensure_part_access(user, part_id)
    csv_text = service.generate_csv(part_id)
    fname = f"investigation_{_safe_filename(part_id)}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/parts/{part_id}/geojson")
def export_part_geojson(
    part_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    service: ReportService = Depends(get_report_service),
) -> Response:
    ensure_part_access(user, part_id)
    fc = service.generate_geojson(part_id)
    fname = f"features_{_safe_filename(part_id)}.geojson"
    return Response(
        content=json.dumps(fc, indent=2),
        media_type="application/geo+json",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "private, no-store",
        },
    )
