"""Authenticated backend proxy for private COG/DSM raster tiles and Martin MVT tiles.

Prevents browsers from needing direct unauthenticated access to internal TiTiler
or Martin instances for tenant-scoped village parts, while enforcing strict
allow-lists (zero arbitrary URL forwarding / SSRF) and preserving Martin v0.15.0
with auto_publish.tables: false.
"""

import logging
import re
from typing import Optional
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
import httpx
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import NotFoundError
from app.core.security import AuthenticatedUser, ensure_part_access, get_current_user
from app.db.session import get_db
from app.models.imagery_asset import ImageryAsset

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tiles", tags=["tiles"])

_ALLOWED_MVT_LAYERS = frozenset({"mvt_cadastral_features", "mvt_topology_flags"})
_ALLOWED_COLORMAPS = frozenset({"terrain", "viridis", "plasma", "magma", "inferno", "gray", "rdylgn"})
_RESCALE_RE = re.compile(r"^-?\d+(?:\.\d+)?,-?\d+(?:\.\d+)?$")


def _titiler_base() -> str:
    s = get_settings()
    return (s.titiler_internal_url or s.titiler_public_url).rstrip("/")


def _martin_base() -> str:
    s = get_settings()
    return (s.martin_internal_url or s.martin_public_url).rstrip("/")


def _resolve_authorized_asset(
    db: Session,
    user: AuthenticatedUser,
    asset_id: UUID,
) -> ImageryAsset:
    asset = db.get(ImageryAsset, asset_id)
    if not asset:
        raise NotFoundError(f"Asset {asset_id} not found.")
    # Enforce scope against either the asset itself or its parent orthomosaic
    if asset.source_asset_id is not None and asset.asset_role in {"dsm", "dtm"}:
        # Allow if user has access to this DSM OR its linked orthomosaic
        if not user.is_superadmin and not (
            user.canonical_role == "admin" and user.allowed_part_ids is None
        ):
            allowed = user.allowed_part_ids or frozenset()
            if str(asset.id) not in allowed and str(asset.source_asset_id) not in allowed:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="User is not authorized to access this elevation asset.",
                )
    else:
        ensure_part_access(user, str(asset.id))
    return asset


@router.get("/cog/{asset_id}/{z}/{x}/{y}")
async def proxy_cog_tile(
    asset_id: UUID,
    z: int,
    x: int,
    y: int,
    colormap_name: Optional[str] = Query(default=None),
    rescale: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if z < 0 or z > 24 or x < 0 or y < 0:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid tile coordinates.")
    if colormap_name and colormap_name not in _ALLOWED_COLORMAPS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unsupported colormap.")
    if rescale and not _RESCALE_RE.match(rescale):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid rescale parameter.")

    asset = _resolve_authorized_asset(db, user, asset_id)
    if not asset.cog_bucket or not asset.cog_object_key:
        raise NotFoundError("COG object is not ready for this asset.")

    s3_url = f"s3://{asset.cog_bucket}/{asset.cog_object_key}"
    upstream = (
        f"{_titiler_base()}/cog/tiles/WebMercatorQuad/{z}/{x}/{y}@1x"
        f"?url={quote(s3_url, safe='')}"
    )
    if colormap_name:
        upstream += f"&colormap_name={colormap_name}"
    if rescale:
        upstream += f"&rescale={rescale}"

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(upstream)
    except httpx.HTTPError as exc:
        logger.warning("TiTiler proxy error for asset %s: %s", asset_id, exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Raster tile service unavailable.")

    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "image/png"),
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/cog/{asset_id}/statistics")
async def proxy_cog_statistics(
    asset_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    asset = _resolve_authorized_asset(db, user, asset_id)
    if not asset.cog_bucket or not asset.cog_object_key:
        raise NotFoundError("COG object is not ready for this asset.")

    s3_url = f"s3://{asset.cog_bucket}/{asset.cog_object_key}"
    upstream = f"{_titiler_base()}/cog/statistics?url={quote(s3_url, safe='')}"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(upstream)
    except httpx.HTTPError as exc:
        logger.warning("TiTiler stats proxy error for asset %s: %s", asset_id, exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Raster statistics service unavailable.")

    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "application/json"),
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/mvt/{layer}/{z}/{x}/{y}")
async def proxy_mvt_tile(
    layer: str,
    z: int,
    x: int,
    y: int,
    part_id: str = Query(..., min_length=1, max_length=128),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    if layer not in _ALLOWED_MVT_LAYERS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown vector tile layer.")
    if z < 0 or z > 24 or x < 0 or y < 0:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid tile coordinates.")

    ensure_part_access(user, part_id)

    upstream = f"{_martin_base()}/{layer}/{z}/{x}/{y}?part_id={quote(part_id, safe='')}"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(upstream)
    except httpx.HTTPError as exc:
        logger.warning("Martin proxy error for layer %s part %s: %s", layer, part_id, exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Vector tile service unavailable.")

    headers = {"Cache-Control": "private, no-store"}
    # Note: httpx automatically decompresses upstream Content-Encoding (e.g. gzip) into resp.content.
    # Never forward upstream Content-Encoding here, or browsers fail with ERR_CONTENT_DECODING_FAILED.
    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "application/x-protobuf"),
        headers=headers,
    )
