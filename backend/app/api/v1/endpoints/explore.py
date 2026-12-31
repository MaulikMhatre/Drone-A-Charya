"""Read-only endpoints for the India-wide WebGIS Explorer.

Serves:
1. Administrative hierarchy dropdowns (State -> District -> Tehsil/Subdistrict -> Village)
   backed by the verified local LGD JSON files in `data/`.
2. Safe HTTP Byte-Range (206 Partial Content) streaming for strictly allow-listed local
   PMTiles archives in `data/`. Path traversal is impossible because keys map to an
   explicit allow-list dictionary.
3. Read-only list of village parts that have active published PMTiles archives in PostGIS.

All external PMTiles datasets served here are reference layers only and do NOT represent
legally verified ownership or official adjudication.
"""

from functools import lru_cache
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import AuthenticatedUser, get_current_user
from app.db.session import get_db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/explore", tags=["explore"])

_CHUNK_SIZE = 64 * 1024  # 64 KiB streaming chunks

# Explicit allow-list: archive_key -> metadata. Zero user input ever touches filesystem paths.
PMTILES_ALLOWLIST: Dict[str, Dict[str, Any]] = {
    "india_states": {
        "filename": "india_states.pmtiles",
        "label": "India State Boundaries",
        "category": "admin",
        "source_layer": "LGD_States",
        "attribution": "Local Government Directory (LGD)",
        "default_visible": True,
    },
    "india_districts": {
        "filename": "india_districts.pmtiles",
        "label": "District Boundaries",
        "category": "admin",
        "source_layer": "LGD_Districts",
        "attribution": "Local Government Directory (LGD)",
        "default_visible": True,
    },
    "lgd_subdistricts": {
        "filename": "lgd_subdistricts.pmtiles",
        "label": "Tehsil / Subdistrict Boundaries",
        "category": "admin",
        "source_layer": "LGD_Subdistricts",
        "attribution": "Local Government Directory (LGD)",
        "default_visible": False,
    },
    "lgd_villages": {
        "filename": "lgd_villages.pmtiles",
        "label": "Village Boundaries",
        "category": "admin",
        "source_layer": "LGD_Villages",
        "attribution": "Local Government Directory (LGD)",
        "default_visible": False,
    },
    "mpbhulekh_parcels": {
        "filename": "MPBhulekh_MP_Plot_Cadastrals.pmtiles",
        "label": "MP Bhulekh Plot Cadastrals (Reference)",
        "category": "cadastral",
        "source_layer": "MPBhulekh_MP_Plot_Cadastrals",
        "attribution": "MP Bhulekh Cadastral Archive (Reference Only)",
        "default_visible": True,
    },
    "mp_buildings": {
        "filename": "madhya_pradesh_buildings.pmtiles",
        "label": "Building Footprints (MP)",
        "category": "physical",
        "source_layer": "buildings",
        "attribution": "OSM / MP Buildings Reference",
        "default_visible": True,
    },
    "mp_roads": {
        "filename": "madhya_pradesh_roads.pmtiles",
        "label": "Roads & Pathways (MP)",
        "category": "physical",
        "source_layer": "roads",
        "attribution": "OSM / MP Roads Reference",
        "default_visible": True,
    },
    "mp_water": {
        "filename": "madhya_pradesh_water.pmtiles",
        "label": "Waterbodies (MP)",
        "category": "water",
        "source_layer": "water",
        "attribution": "OSM / MP Water Reference",
        "default_visible": True,
    },
    "mp_waterways": {
        "filename": "madhya_pradesh_waterways.pmtiles",
        "label": "Waterways & Streams (MP)",
        "category": "water",
        "source_layer": "waterways",
        "attribution": "OSM / MP Waterways Reference",
        "default_visible": False,
    },
    "sector_buildings": {
        "filename": "sector_buildings.pmtiles",
        "label": "Bhopal Sector Buildings (Overture)",
        "category": "physical",
        "source_layer": "building",
        "attribution": "Overture Maps Reference (Bhopal Sector)",
        "default_visible": False,
    },
    "sector_roads": {
        "filename": "sector_roads.pmtiles",
        "label": "Bhopal Sector Roads (Overture)",
        "category": "physical",
        "source_layer": "segment",
        "attribution": "Overture Maps Reference (Bhopal Sector)",
        "default_visible": False,
    },
    "sector_water": {
        "filename": "sector_water.pmtiles",
        "label": "Bhopal Sector Water (Overture)",
        "category": "water",
        "source_layer": "water",
        "attribution": "Overture Maps Reference (Bhopal Sector)",
        "default_visible": False,
    },
}


def _resolve_data_dir() -> Path:
    settings = get_settings()
    candidates = [
        Path(settings.reference_data_dir).resolve() / "data",
        Path(__file__).resolve().parents[5] / "data",
        Path("data").resolve(),
    ]
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[1]


def _resolve_pmtiles_path(archive_key: str) -> Tuple[Path, Dict[str, Any]]:
    meta = PMTILES_ALLOWLIST.get(archive_key)
    if meta is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown PMTiles archive key '{archive_key}'.",
        )
    data_dir = _resolve_data_dir().resolve()
    file_path = (data_dir / meta["filename"]).resolve()
    if data_dir not in file_path.parents or not file_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"PMTiles archive '{archive_key}' is not available on disk.",
        )
    return file_path, meta


def _read_pmtiles_header_bounds(file_path: Path) -> Dict[str, Any]:
    """Reads PMTiles v3 min/max zoom and bounds via header without loading archive."""
    try:
        from pmtiles.reader import MmapSource, Reader

        with open(file_path, "rb") as fh:
            reader = Reader(MmapSource(fh))
            hdr = reader.header()
            return {
                "min_zoom": int(hdr.get("min_zoom", 0)),
                "max_zoom": int(hdr.get("max_zoom", 14)),
                "bounds": [
                    round(hdr["min_lon_e7"] / 1e7, 5),
                    round(hdr["min_lat_e7"] / 1e7, 5),
                    round(hdr["max_lon_e7"] / 1e7, 5),
                    round(hdr["max_lat_e7"] / 1e7, 5),
                ],
                "center": [
                    round(hdr.get("center_lon_e7", 0) / 1e7, 5),
                    round(hdr.get("center_lat_e7", 0) / 1e7, 5),
                    int(hdr.get("center_zoom", 5)),
                ],
            }
    except Exception:
        logger.debug("Failed to read PMTiles header for %s", file_path, exc_info=True)
        return {"min_zoom": 0, "max_zoom": 14, "bounds": None, "center": None}


def _parse_range_header(range_header: str, file_size: int) -> Tuple[int, int]:
    """Parses a single HTTP bytes=start-end Range header safely."""
    if not range_header.startswith("bytes="):
        raise HTTPException(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            detail="Only 'bytes=' range unit is supported.",
            headers={"Content-Range": f"bytes */{file_size}"},
        )
    spec = range_header[6:].strip()
    if "," in spec or "-" not in spec:
        raise HTTPException(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            detail="Only single byte ranges are supported.",
            headers={"Content-Range": f"bytes */{file_size}"},
        )
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "":
            suffix = int(end_s)
            if suffix <= 0:
                raise ValueError("Invalid suffix")
            start = max(0, file_size - suffix)
            end = file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else file_size - 1
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            detail="Malformed Range header.",
            headers={"Content-Range": f"bytes */{file_size}"},
        ) from exc

    if start < 0 or end < start or start >= file_size:
        raise HTTPException(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            detail="Requested range is out of bounds.",
            headers={"Content-Range": f"bytes */{file_size}"},
        )
    end = min(end, file_size - 1)
    return start, end


def _iter_file_range(file_path: Path, start: int, end: int) -> Iterator[bytes]:
    remaining = end - start + 1
    with open(file_path, "rb") as fh:
        fh.seek(start)
        while remaining > 0:
            chunk = fh.read(min(_CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


@lru_cache(maxsize=1)
def _load_admin_data() -> Dict[str, Any]:
    data_dir = _resolve_data_dir()
    hierarchy_path = data_dir / "admin_hierarchy_indexed.json"
    if not hierarchy_path.is_file():
        return {
            "states": [],
            "districtsByState": {},
            "subdistrictsByDistrict": {},
            "villagesBySubdistrict": {},
            "district_centroids": {},
            "subdistrict_centroids": {},
            "village_centroids": {},
        }

    hierarchy = json.loads(hierarchy_path.read_text(encoding="utf-8"))

    def _read_json(name: str) -> Dict[str, Any]:
        p = data_dir / name
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
        return {}

    return {
        "states": hierarchy.get("states", []),
        "districtsByState": hierarchy.get("districtsByState", {}),
        "subdistrictsByDistrict": hierarchy.get("subdistrictsByDistrict", {}),
        "villagesBySubdistrict": hierarchy.get("villagesBySubdistrict", {}),
        "district_centroids": _read_json("district_centroids.json"),
        "subdistrict_centroids": _read_json("subdistrict_centroids.json"),
        "village_centroids": _read_json("village_centroids.json"),
    }


def _enrich_centroid(
    items: List[Dict[str, Any]],
    centroids: Dict[str, List[float]],
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in items:
        code = str(item.get("code", ""))
        pt = centroids.get(code)
        out.append(
            {
                "name": item.get("name", ""),
                "code": code,
                "lgd": item.get("lgd"),
                "centroid": pt if isinstance(pt, list) and len(pt) == 2 else None,
            }
        )
    return out


@router.get("/pmtiles")
def list_pmtiles_catalog(request: Request) -> List[Dict[str, Any]]:
    """Lists all available allow-listed local PMTiles reference archives with zoom/bounds."""
    base_url = str(request.base_url).rstrip("/")
    catalog: List[Dict[str, Any]] = []
    for key, meta in PMTILES_ALLOWLIST.items():
        data_dir = _resolve_data_dir().resolve()
        file_path = (data_dir / meta["filename"]).resolve()
        available = data_dir in file_path.parents and file_path.is_file()
        hdr = _read_pmtiles_header_bounds(file_path) if available else {}
        catalog.append(
            {
                "key": key,
                "label": meta["label"],
                "category": meta["category"],
                "source_layer": meta["source_layer"],
                "attribution": meta["attribution"],
                "default_visible": meta["default_visible"],
                "available": available,
                "size_bytes": file_path.stat().st_size if available else 0,
                "url": f"{base_url}/api/v1/explore/pmtiles/{key}" if available else None,
                **hdr,
            }
        )
    return catalog


@router.head("/pmtiles/{archive_key}")
def head_pmtiles_archive(archive_key: str) -> Response:
    file_path, _ = _resolve_pmtiles_path(archive_key)
    file_size = file_path.stat().st_size
    return Response(
        status_code=status.HTTP_200_OK,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
            "Content-Type": "application/octet-stream",
            "Cache-Control": "public, max-age=3600",
        },
    )


@router.get("/pmtiles/{archive_key}")
def stream_pmtiles_archive(archive_key: str, request: Request) -> Response:
    """Streams byte ranges from allow-listed local PMTiles archives (HTTP 206)."""
    file_path, _ = _resolve_pmtiles_path(archive_key)
    file_size = file_path.stat().st_size
    range_header = request.headers.get("range") or request.headers.get("Range")

    if not range_header:
        return StreamingResponse(
            _iter_file_range(file_path, 0, file_size - 1),
            status_code=status.HTTP_200_OK,
            media_type="application/octet-stream",
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(file_size),
                "Cache-Control": "public, max-age=3600",
            },
        )

    start, end = _parse_range_header(range_header, file_size)
    length = end - start + 1
    return StreamingResponse(
        _iter_file_range(file_path, start, end),
        status_code=status.HTTP_206_PARTIAL_CONTENT,
        media_type="application/octet-stream",
        headers={
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(length),
            "Cache-Control": "public, max-age=3600",
        },
    )


@router.get("/admin/states")
def list_states() -> List[Dict[str, Any]]:
    data = _load_admin_data()
    return [
        {
            "name": s.get("name", ""),
            "code": str(s.get("code", "")),
            "lgd": s.get("lgd"),
        }
        for s in data["states"]
    ]


@router.get("/admin/districts")
def list_districts(state_code: str = Query(..., min_length=1, max_length=16)) -> List[Dict[str, Any]]:
    data = _load_admin_data()
    items = data["districtsByState"].get(state_code, [])
    return _enrich_centroid(items, data["district_centroids"])


@router.get("/admin/subdistricts")
def list_subdistricts(
    district_code: str = Query(..., min_length=1, max_length=16),
) -> List[Dict[str, Any]]:
    data = _load_admin_data()
    items = data["subdistrictsByDistrict"].get(district_code, [])
    return _enrich_centroid(items, data["subdistrict_centroids"])


@router.get("/admin/villages")
def list_villages(
    subdistrict_code: str = Query(..., min_length=1, max_length=16),
    q: Optional[str] = Query(default=None, max_length=128),
) -> List[Dict[str, Any]]:
    data = _load_admin_data()
    items = data["villagesBySubdistrict"].get(subdistrict_code, [])
    if q:
        needle = q.strip().lower()
        items = [
            it
            for it in items
            if needle in str(it.get("name", "")).lower() or needle in str(it.get("lgd", "")).lower()
        ]
    return _enrich_centroid(items[:500], data["village_centroids"])


@router.get("/published-parts")
def list_published_parts(
    near_lng: Optional[float] = Query(default=None, ge=-180.0, le=180.0),
    near_lat: Optional[float] = Query(default=None, ge=-90.0, le=90.0),
    max_distance_km: float = Query(default=5.0, ge=0.1, le=50.0),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    """Lists processed/published village parts scoped to the caller's authorized tenant/parts.

    When near_lng/near_lat are supplied (e.g., selected village centroid), computes
    actual PostGIS distance to each imagery footprint so callers can honestly distinguish
    spatially linked imagery from unlinked parts. Never matches by name alone.
    """
    unrestricted = user.is_superadmin or (user.canonical_role == "admin" and user.allowed_part_ids is None)
    params: Dict[str, Any] = {}
    scope_clause = ""
    if not unrestricted:
        allowed = sorted(user.allowed_part_ids or ())
        if not allowed:
            return []
        scope_clause = "AND ia.id::text = ANY(:allowed_ids)"
        params["allowed_ids"] = allowed

    dist_select = "NULL::double precision AS distance_m"
    if near_lng is not None and near_lat is not None:
        params["near_lng"] = near_lng
        params["near_lat"] = near_lat
        dist_select = """
            CASE
                WHEN ia.footprint IS NOT NULL THEN ST_Distance(
                    ST_Transform(ia.footprint, 32643),
                    ST_Transform(ST_SetSRID(ST_Point(:near_lng, :near_lat), 4326), 32643)
                )
                WHEN (ia.metadata_json->'bounds_wgs84') IS NOT NULL
                     AND jsonb_array_length(ia.metadata_json->'bounds_wgs84') = 4 THEN ST_Distance(
                    ST_Transform(ST_MakeEnvelope(
                        (ia.metadata_json->'bounds_wgs84'->>0)::float,
                        (ia.metadata_json->'bounds_wgs84'->>1)::float,
                        (ia.metadata_json->'bounds_wgs84'->>2)::float,
                        (ia.metadata_json->'bounds_wgs84'->>3)::float,
                        4326
                    ), 32643),
                    ST_Transform(ST_SetSRID(ST_Point(:near_lng, :near_lat), 4326), 32643)
                )
                ELSE NULL
            END AS distance_m
        """

    settings = get_settings()
    rows = db.execute(
        text(
            f"""
            SELECT
                ia.id::text AS part_id,
                ia.filename,
                ia.crs,
                ia.metadata_json->'bounds_wgs84' AS bounds_wgs84,
                pj.id::text AS job_id,
                pj.status,
                COALESCE((pj.result_json->>'feature_count')::int, 0) AS feature_count,
                pv.version_number,
                pv.archive_bucket,
                pv.archive_object_key,
                pv.archive_sha256,
                pv.published_at,
                {dist_select}
            FROM imagery_assets ia
            LEFT JOIN LATERAL (
                SELECT id, status, result_json, updated_at
                FROM processing_jobs
                WHERE asset_id = ia.id
                ORDER BY updated_at DESC
                LIMIT 1
            ) pj ON TRUE
            LEFT JOIN LATERAL (
                SELECT version_number, archive_bucket, archive_object_key, archive_sha256, published_at
                FROM publication_versions
                WHERE part_id = ia.id::text AND status = 'published' AND is_current = TRUE
                ORDER BY version_number DESC
                LIMIT 1
            ) pv ON TRUE
            WHERE ia.asset_role = 'orthomosaic'
              AND ia.cog_verified = TRUE
              {scope_clause}
            ORDER BY (pv.version_number IS NOT NULL) DESC, pj.updated_at DESC NULLS LAST
            LIMIT 25
            """
        ),
        params,
    ).fetchall()
    s3_public = settings.s3_public_endpoint_url.rstrip("/")
    max_dist_m = max_distance_km * 1000.0
    out: List[Dict[str, Any]] = []
    for r in rows:
        dist_m = float(r[12]) if r[12] is not None else None
        pmtiles_url = (
            f"{s3_public}/{r[8]}/{r[9]}" if r[8] and r[9] else None
        )
        out.append(
            {
                "part_id": r[0],
                "filename": r[1],
                "crs": r[2],
                "bounds_wgs84": r[3],
                "job_id": r[4],
                "status": r[5],
                "feature_count": int(r[6] or 0),
                "published_version": int(r[7]) if r[7] is not None else None,
                "pmtiles_url": pmtiles_url,
                "archive_sha256": r[10],
                "published_at": r[11].isoformat() if r[11] else None,
                "distance_m": round(dist_m, 1) if dist_m is not None else None,
                "spatially_near": (dist_m is not None and dist_m <= max_dist_m) if (near_lng is not None and near_lat is not None) else None,
            }
        )
    if near_lng is not None and near_lat is not None:
        out.sort(key=lambda item: (item["distance_m"] is None, item["distance_m"] or 0.0))
    return out
