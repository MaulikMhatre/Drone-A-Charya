"""Real PMTiles v3 packaging and validation using PostGIS ST_AsMVT + Protomaps pmtiles."""

from dataclasses import asdict, dataclass, field
import gzip
import hashlib
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pmtiles.reader import Reader
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer
import psycopg

FORBIDDEN_PUBLIC_FIELDS = frozenset({"owner_name", "survey_no", "ulpin", "review_note", "reviewed_by", "editor_id"})
_PM_TILES_V3_MAGIC = b"PMTiles\x03"
_CHUNK_SIZE = 8 * 1024 * 1024
_DISCLAIMER = (
    "Machine-assisted review data — not a legal land title or legally surveyed cadastral boundary."
)


@dataclass(frozen=True)
class PmtilesBuildResult:
    output_path: str
    packager_engine: str
    tile_count: int
    min_zoom: int
    max_zoom: int
    bounds_wgs84: List[float]
    archive_size_bytes: int


@dataclass(frozen=True)
class PmtilesValidationResult:
    is_valid: bool
    errors: List[str] = field(default_factory=list)
    tile_count: int = 0
    min_zoom: Optional[int] = None
    max_zoom: Optional[int] = None
    archive_size_bytes: int = 0
    archive_sha256: Optional[str] = None
    layers: List[str] = field(default_factory=list)
    sample_tiles_verified: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def compute_file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def lonlat_to_tile_xy(lon: float, lat: float, zoom: int) -> Tuple[int, int]:
    """Converts WGS84 lon/lat to WebMercator XYZ tile coordinates."""
    lat_clamped = max(-85.05112878, min(85.05112878, lat))
    n = 1 << zoom
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat_clamped)
    y = int((1.0 - math.log(math.tan(lat_rad) + (1.0 / math.cos(lat_rad))) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def iter_tiles_for_bounds(
    bounds_wgs84: Sequence[float],
    min_zoom: int,
    max_zoom: int,
    *,
    max_tiles: int = 5000,
) -> List[Tuple[int, int, int]]:
    """Returns WebMercator (z, x, y) tiles covering `bounds_wgs84`, sorted by PMTiles tile ID."""
    west, south, east, north = [float(v) for v in bounds_wgs84]
    tiles: List[Tuple[int, int, int]] = []
    for z in range(min_zoom, max_zoom + 1):
        x_min, y_min = lonlat_to_tile_xy(west, north, z)
        x_max, y_max = lonlat_to_tile_xy(east, south, z)
        for x in range(x_min, x_max + 1):
            for y in range(y_min, y_max + 1):
                tiles.append((z, x, y))
                if len(tiles) > max_tiles:
                    raise ValueError(
                        f"Tile grid exceeds safety cap ({max_tiles} tiles). "
                        "Narrow zoom range or split village part."
                    )
    tiles.sort(key=lambda t: zxy_to_tileid(t[0], t[1], t[2]))
    return tiles


def _build_metadata(
    *,
    part_id: str,
    publication_id: str,
    version_number: int,
    min_zoom: int,
    max_zoom: int,
    include_public_flags: bool,
) -> Dict[str, Any]:
    vector_layers = [
        {
            "id": "cadastral_features",
            "description": "Public non-PII candidate cadastral geometry snapshot",
            "minzoom": min_zoom,
            "maxzoom": max_zoom,
            "fields": {
                "id": "String",
                "feature_type": "String",
                "stage": "String",
                "feature_version": "Number",
                "area_sqm": "Number",
                "confidence_score": "Number",
                "routing_tier": "String",
                "has_overlap": "Boolean",
                "publication_id": "String",
            },
        }
    ]
    if include_public_flags:
        vector_layers.append(
            {
                "id": "topology_flags",
                "description": "Public non-PII active unresolved topology review candidates",
                "minzoom": min_zoom,
                "maxzoom": max_zoom,
                "fields": {
                    "id": "String",
                    "flag_type": "String",
                    "severity": "String",
                    "overlap_area_sqm": "Number",
                },
            }
        )

    return {
        "name": f"drone-acharya-{part_id}-v{version_number}",
        "description": f"Versioned public PMTiles archive for village part {part_id} (v{version_number})",
        "format": "pbf",
        "type": "overlay",
        "version": str(version_number),
        "attribution": _DISCLAIMER,
        "data_classification": "public_non_pii",
        "publication_id": publication_id,
        "vector_layers": vector_layers,
    }


def _fetch_tile_mvt(
    cur,
    *,
    publication_id: str,
    part_id: str,
    z: int,
    x: int,
    y: int,
    include_public_flags: bool,
) -> bytes:
    """Renders one combined MVT tile strictly from the immutable snapshot (zero PII)."""
    cur.execute(
        """
        WITH env AS (
            SELECT
                ST_TileEnvelope(%s, %s, %s) AS bbox_3857,
                ST_Transform(ST_TileEnvelope(%s, %s, %s), 4326) AS bbox_4326
        ),
        feat_mvt AS (
            SELECT ST_AsMVT(q, 'cadastral_features', 4096, 'geom') AS mvt
            FROM (
                SELECT
                    s.feature_id::text AS id,
                    s.feature_type,
                    s.stage,
                    s.feature_version,
                    COALESCE(s.area_sqm, 0)::float8 AS area_sqm,
                    COALESCE(s.confidence_score, 0)::float8 AS confidence_score,
                    COALESCE(s.routing_tier, 'LOW') AS routing_tier,
                    s.has_overlap,
                    s.publication_id::text AS publication_id,
                    ST_AsMVTGeom(ST_Transform(s.geom, 3857), e.bbox_3857, 4096, 64, true) AS geom
                FROM publication_snapshot_features s
                CROSS JOIN env e
                WHERE s.publication_id = %s::uuid
                  AND s.geom && e.bbox_4326
                  AND ST_Intersects(s.geom, e.bbox_4326)
            ) q
            WHERE geom IS NOT NULL
        ),
        flag_mvt AS (
            SELECT CASE
                WHEN %s THEN (
                    SELECT ST_AsMVT(fq, 'topology_flags', 4096, 'geom')
                    FROM (
                        SELECT
                            tf.id::text AS id,
                            tf.flag_type,
                            tf.severity,
                            COALESCE(tf.overlap_area_sqm, 0)::float8 AS overlap_area_sqm,
                            ST_AsMVTGeom(ST_Transform(tf.flag_geom, 3857), e.bbox_3857, 4096, 64, true) AS geom
                        FROM topology_flags tf
                        CROSS JOIN env e
                        WHERE tf.part_id = %s
                          AND tf.resolved = FALSE
                          AND tf.is_active = TRUE
                          AND tf.flag_geom IS NOT NULL
                          AND tf.flag_geom && e.bbox_4326
                          AND ST_Intersects(tf.flag_geom, e.bbox_4326)
                          AND tf.feature_a_id IN (
                              SELECT feature_id FROM publication_snapshot_features
                              WHERE publication_id = %s::uuid
                          )
                    ) fq
                    WHERE geom IS NOT NULL
                )
                ELSE ''::bytea
            END AS mvt
        )
        SELECT COALESCE((SELECT mvt FROM feat_mvt), ''::bytea)
               || COALESCE((SELECT mvt FROM flag_mvt), ''::bytea)
        """,
        (z, x, y, z, x, y, publication_id, include_public_flags, part_id, publication_id),
    )
    row = cur.fetchone()
    if not row or not row[0]:
        return b""
    return bytes(row[0])


def build_pmtiles_from_snapshot(
    conn: psycopg.Connection,
    *,
    publication_id: str,
    part_id: str,
    version_number: int,
    bounds_wgs84: Sequence[float],
    output_path: str,
    min_zoom: int = 12,
    max_zoom: int = 20,
    include_public_flags: bool = False,
    max_tiles: int = 5000,
) -> PmtilesBuildResult:
    """Packages a real PMTiles v3 archive from `publication_snapshot_features`."""
    tiles = iter_tiles_for_bounds(bounds_wgs84, min_zoom, max_zoom, max_tiles=max_tiles)
    if not tiles:
        raise ValueError("No tiles generated for publication bounds.")

    west, south, east, north = [float(v) for v in bounds_wgs84]
    center_lon = (west + east) / 2.0
    center_lat = (south + north) / 2.0
    center_zoom = min(max_zoom, max(min_zoom, (min_zoom + max_zoom) // 2))

    written_tiles = 0
    try:
        with open(output_path, "wb") as out_fh:
            writer = Writer(out_fh)
            with conn.cursor() as cur:
                for z, x, y in tiles:
                    raw_mvt = _fetch_tile_mvt(
                        cur,
                        publication_id=publication_id,
                        part_id=part_id,
                        z=z,
                        x=x,
                        y=y,
                        include_public_flags=include_public_flags,
                    )
                    if not raw_mvt:
                        continue
                    gz_mvt = gzip.compress(raw_mvt, compresslevel=6)
                    writer.write_tile(zxy_to_tileid(z, x, y), gz_mvt)
                    written_tiles += 1

            if written_tiles == 0:
                raise ValueError("Generated PMTiles archive would contain zero non-empty tiles.")

            header = {
                "tile_type": TileType.MVT,
                "tile_compression": Compression.GZIP,
                "internal_compression": Compression.GZIP,
                "min_zoom": min_zoom,
                "max_zoom": max_zoom,
                "min_lon_e7": int(round(west * 1e7)),
                "min_lat_e7": int(round(south * 1e7)),
                "max_lon_e7": int(round(east * 1e7)),
                "max_lat_e7": int(round(north * 1e7)),
                "center_zoom": center_zoom,
                "center_lon_e7": int(round(center_lon * 1e7)),
                "center_lat_e7": int(round(center_lat * 1e7)),
            }
            metadata = _build_metadata(
                part_id=part_id,
                publication_id=publication_id,
                version_number=version_number,
                min_zoom=min_zoom,
                max_zoom=max_zoom,
                include_public_flags=include_public_flags,
            )
            writer.finalize(header, metadata)
    except Exception:
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        raise

    return PmtilesBuildResult(
        output_path=output_path,
        packager_engine="postgis_mvt_pmtiles_v3",
        tile_count=written_tiles,
        min_zoom=min_zoom,
        max_zoom=max_zoom,
        bounds_wgs84=[west, south, east, north],
        archive_size_bytes=os.path.getsize(output_path),
    )


def validate_pmtiles_archive(
    path: str,
    *,
    expected_min_tiles: int = 1,
    expected_bounds: Optional[Sequence[float]] = None,
) -> PmtilesValidationResult:
    """Independently validates PMTiles v3 magic header, metadata, PII exclusion, and tile decoding."""
    errors: List[str] = []
    if not os.path.isfile(path) or os.path.getsize(path) < 127:
        return PmtilesValidationResult(
            is_valid=False,
            errors=["PMTiles archive is missing or smaller than the 127-byte v3 header."],
        )

    size_bytes = os.path.getsize(path)
    with open(path, "rb") as fh:
        magic = fh.read(8)
    if magic != _PM_TILES_V3_MAGIC:
        return PmtilesValidationResult(
            is_valid=False,
            archive_size_bytes=size_bytes,
            errors=[f"Invalid PMTiles magic header: {magic!r}, expected {_PM_TILES_V3_MAGIC!r}."],
        )

    layers: List[str] = []
    sample_verified = 0
    tile_count = 0
    min_zoom: Optional[int] = None
    max_zoom: Optional[int] = None

    try:
        with open(path, "rb") as fh:
            def _read_bytes(offset: int, length: int) -> bytes:
                fh.seek(offset)
                return fh.read(length)

            reader = Reader(_read_bytes)
            header = reader.header()
            metadata = reader.metadata()

            if header.get("tile_type") != TileType.MVT:
                errors.append(f"Unexpected tile_type: {header.get('tile_type')} (expected MVT).")
            if header.get("tile_compression") != Compression.GZIP:
                errors.append(f"Unexpected tile_compression: {header.get('tile_compression')} (expected GZIP).")

            tile_count = int(header.get("addressed_tiles_count", 0) or 0)
            min_zoom = header.get("min_zoom")
            max_zoom = header.get("max_zoom")

            if tile_count < expected_min_tiles:
                errors.append(f"Archive contains {tile_count} tiles, expected at least {expected_min_tiles}.")

            vector_layers = metadata.get("vector_layers") if isinstance(metadata, dict) else None
            if not isinstance(vector_layers, list) or not vector_layers:
                errors.append("PMTiles metadata is missing required 'vector_layers' declaration.")
            else:
                for layer in vector_layers:
                    lid = str(layer.get("id", ""))
                    layers.append(lid)
                    fields = layer.get("fields") or {}
                    leaked = sorted(set(fields.keys()) & FORBIDDEN_PUBLIC_FIELDS)
                    if leaked:
                        errors.append(
                            f"PII/restricted fields leaked in public vector layer '{lid}': {leaked}."
                        )

            # Verify real sample tiles decode cleanly as gzip MVT
            if expected_bounds and len(expected_bounds) == 4 and max_zoom is not None:
                west, south, east, north = [float(v) for v in expected_bounds]
                cx, cy = lonlat_to_tile_xy((west + east) / 2.0, (south + north) / 2.0, int(max_zoom))
                sample = reader.get(int(max_zoom), cx, cy)
                if sample:
                    decoded = gzip.decompress(sample)
                    if len(decoded) == 0:
                        errors.append("Sample tile decompressed to empty MVT bytes.")
                    else:
                        sample_verified += 1
                else:
                    # Try min_zoom center tile if max_zoom center happens to be empty
                    mz = int(min_zoom or max_zoom)
                    mcx, mcy = lonlat_to_tile_xy((west + east) / 2.0, (south + north) / 2.0, mz)
                    sample_min = reader.get(mz, mcx, mcy)
                    if sample_min:
                        decoded = gzip.decompress(sample_min)
                        if len(decoded) == 0:
                            errors.append("Sample min-zoom tile decompressed to empty MVT bytes.")
                        else:
                            sample_verified += 1

            if sample_verified == 0 and expected_bounds and not errors:
                errors.append("Could not read back a valid sample tile from generated PMTiles archive.")
    except Exception as exc:
        errors.append(f"Failed to read/validate PMTiles archive: {exc}")

    sha256 = compute_file_sha256(path) if not errors else None
    return PmtilesValidationResult(
        is_valid=len(errors) == 0,
        errors=errors,
        tile_count=tile_count,
        min_zoom=min_zoom,
        max_zoom=max_zoom,
        archive_size_bytes=size_bytes,
        archive_sha256=sha256,
        layers=layers,
        sample_tiles_verified=sample_verified,
    )
