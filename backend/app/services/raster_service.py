"""Stage 1 raster validation, DSM alignment checks, COG conversion, and verification."""

from dataclasses import asdict, dataclass, field
import hashlib
import logging
import math
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.errors import RasterioIOError
from rasterio.shutil import copy as rio_copy
from rasterio.transform import Affine
from rasterio.warp import transform_bounds

logger = logging.getLogger(__name__)

# Valid TIFF and BigTIFF magic headers (little-endian and big-endian)
_TIFF_MAGIC_HEADERS = (
    b"II*\x00",  # Classic TIFF, little-endian
    b"MM\x00*",  # Classic TIFF, big-endian
    b"II+\x00",  # BigTIFF, little-endian
    b"MM\x00+",  # BigTIFF, big-endian
)

_ELEVATION_KEYWORDS = ("dsm", "dem", "dtm", "elev", "elevation", "height", "surface", "terrain")
_FLOAT_DTYPES = {"float32", "float64"}
_SUPPORTED_DSM_DTYPES = {"float32", "float64", "int16", "uint16", "int32", "uint32"}
_RGB_COLOR_INTERPS = {"red", "green", "blue"}
_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB streaming hash buffer


def _sanitize_json_value(value: Any) -> Any:
    """Replaces non-finite floats (NaN/Inf) with None for RFC 8259 / PostgreSQL JSONB safety."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(v) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_json_value(v) for v in value]
    return value


@dataclass
class RasterValidationReport:
    is_valid: bool
    validation_status: str  # valid | valid_with_warnings | invalid
    asset_role: str
    dsm_status: str  # missing | embedded | not_applicable | unknown
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    driver: Optional[str] = None
    crs: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    band_count: Optional[int] = None
    dtype: Optional[str] = None
    dtypes: List[str] = field(default_factory=list)
    gsd_x: Optional[float] = None
    gsd_y: Optional[float] = None
    nodata: Optional[float] = None
    bounds_native: Optional[List[float]] = None
    bounds_wgs84: Optional[List[float]] = None
    transform: Optional[List[float]] = None
    has_rgb: bool = False
    has_valid_pixels: bool = False
    nodata_ratio_sample: Optional[float] = None
    band_descriptions: List[Optional[str]] = field(default_factory=list)
    color_interp: List[str] = field(default_factory=list)
    tags: Dict[str, Any] = field(default_factory=dict)

    def to_report_dict(self) -> Dict[str, Any]:
        data = _sanitize_json_value(asdict(self))
        if isinstance(self.nodata, float) and math.isnan(self.nodata):
            data["nodata_is_nan"] = True
        return data


@dataclass
class AlignmentReport:
    is_aligned: bool
    pixel_grid_aligned: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    crs_match: bool = False
    overlap_ratio_ortho: float = 0.0
    overlap_ratio_dsm: float = 0.0
    resolution_ratio_x: Optional[float] = None
    resolution_ratio_y: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json_value(asdict(self))


@dataclass
class CogVerificationResult:
    is_compliant: bool
    errors: List[str] = field(default_factory=list)
    layout: Optional[str] = None
    compression: Optional[str] = None
    predictor: Optional[str] = None
    is_tiled: bool = False
    block_shapes: List[List[int]] = field(default_factory=list)
    has_overviews: bool = False
    overviews: List[List[int]] = field(default_factory=list)
    cog_size_bytes: int = 0
    cog_sha256: Optional[str] = None
    crs: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    band_count: Optional[int] = None
    dtype: Optional[str] = None
    gsd_x: Optional[float] = None
    gsd_y: Optional[float] = None
    nodata: Optional[float] = None
    bounds_wgs84: Optional[List[float]] = None
    transform: Optional[List[float]] = None

    def to_dict(self) -> Dict[str, Any]:
        data = _sanitize_json_value(asdict(self))
        if isinstance(self.nodata, float) and math.isnan(self.nodata):
            data["nodata_is_nan"] = True
        return data


def compute_sha256(file_path: str) -> str:
    """Computes SHA-256 hex digest using bounded-memory streaming reads."""
    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def verify_tiff_header(file_path: str) -> None:
    """Checks that file exists, is non-empty, and starts with a TIFF/BigTIFF header."""
    if not os.path.isfile(file_path):
        raise ValueError(f"Raster file does not exist: {file_path}")
    size = os.path.getsize(file_path)
    if size < 8:
        raise ValueError("File is too small to be a valid TIFF/GeoTIFF raster.")
    with open(file_path, "rb") as fh:
        magic = fh.read(4)
    if magic not in _TIFF_MAGIC_HEADERS:
        raise ValueError(
            f"Invalid TIFF header bytes ({magic!r}). File is not a genuine TIFF/BigTIFF raster."
        )


def _has_elevation_hint(desc: Optional[str], tags: Dict[str, Any]) -> bool:
    parts = [desc or ""]
    for key in ("DESCRIPTION", "NAME", "BAND_NAME", "LAYER_NAME", "TYPE"):
        val = tags.get(key)
        if val:
            parts.append(str(val))
    combined = " ".join(parts).lower()
    return any(keyword in combined for keyword in _ELEVATION_KEYWORDS)


def _is_valid_wgs84_bounds(bounds: Tuple[float, float, float, float]) -> bool:
    west, south, east, north = bounds
    if not all(math.isfinite(v) for v in bounds):
        return False
    if not (-180.0 <= west <= 180.0 and -180.0 <= east <= 180.0):
        return False
    if not (-90.0 <= south <= 90.0 and -90.0 <= north <= 90.0):
        return False
    if east <= west or north <= south:
        return False
    return True


def _sample_valid_pixels(src: rasterio.DatasetReader) -> Tuple[bool, Optional[float]]:
    """Checks whether raster contains readable non-nodata pixels using a small decimated read."""
    max_dim = 256
    out_h = min(max_dim, src.height)
    out_w = min(max_dim, src.width)
    try:
        sample = src.read(
            indexes=1,
            out_shape=(out_h, out_w),
            resampling=Resampling.nearest,
            masked=True,
        )
        if sample.size == 0:
            return False, 1.0
        mask = np.ma.getmaskarray(sample)
        nodata_ratio = float(mask.sum()) / float(sample.size)
        valid_values = sample.compressed()
        if valid_values.size == 0:
            return False, 1.0
        if np.issubdtype(valid_values.dtype, np.floating):
            finite_count = int(np.isfinite(valid_values).sum())
            if finite_count == 0:
                return False, 1.0
        return True, round(nodata_ratio, 4)
    except Exception:
        return False, None


def validate_raster(
    file_path: str,
    *,
    asset_role: str = "orthomosaic",
    max_dimension: int = 200_000,
) -> RasterValidationReport:
    """Validates TIFF integrity, CRS, bounds, resolution, bands, nodata, and DSM status."""
    errors: List[str] = []
    warnings: List[str] = []

    if asset_role not in {"orthomosaic", "dsm", "dtm"}:
        return RasterValidationReport(
            is_valid=False,
            validation_status="invalid",
            asset_role=asset_role,
            dsm_status="unknown",
            errors=[f"Unsupported asset_role '{asset_role}'."],
        )

    try:
        verify_tiff_header(file_path)
    except ValueError as exc:
        return RasterValidationReport(
            is_valid=False,
            validation_status="invalid",
            asset_role=asset_role,
            dsm_status="unknown",
            errors=[str(exc)],
        )

    try:
        with rasterio.open(file_path) as src:
            driver = src.driver
            width = src.width
            height = src.height
            band_count = src.count
            dtypes = list(src.dtypes)
            primary_dtype = dtypes[0] if dtypes else None
            nodata = float(src.nodata) if src.nodata is not None else None
            descriptions = [d for d in src.descriptions]
            color_interp = [ci.name for ci in src.colorinterp]
            tags = dict(src.tags())
            affine_vals = list(src.transform)[:6]

            if driver != "GTiff":
                errors.append(f"Expected GTiff driver, got '{driver}'.")

            if width <= 0 or height <= 0:
                errors.append(f"Invalid raster dimensions: {width}x{height}.")
            elif width > max_dimension or height > max_dimension:
                errors.append(
                    f"Raster dimensions {width}x{height} exceed limit of {max_dimension}."
                )

            if band_count < 1:
                errors.append("Raster has zero bands.")

            # CRS & transform checks
            crs_str = src.crs.to_string() if src.crs else None
            bounds_native = [
                float(src.bounds.left),
                float(src.bounds.bottom),
                float(src.bounds.right),
                float(src.bounds.top),
            ]
            bounds_wgs84: Optional[List[float]] = None

            if not src.crs:
                errors.append("Missing CRS metadata. Georeferenced GeoTIFF with valid CRS is required.")
            elif src.transform == Affine.identity():
                errors.append("Raster has an identity geotransform (not georeferenced).")
            else:
                try:
                    wgs84 = transform_bounds(
                        src.crs,
                        "EPSG:4326",
                        src.bounds.left,
                        src.bounds.bottom,
                        src.bounds.right,
                        src.bounds.top,
                        densify_pts=21,
                    )
                    if not _is_valid_wgs84_bounds(wgs84):
                        errors.append(
                            f"Transformed WGS84 bounds are invalid or out of range: {list(wgs84)}."
                        )
                    else:
                        bounds_wgs84 = [float(v) for v in wgs84]
                except Exception as exc:
                    errors.append(f"Failed to transform bounds to EPSG:4326: {exc}")

            # Resolution / GSD checks
            gsd_x = abs(float(src.res[0])) if src.res else None
            gsd_y = abs(float(src.res[1])) if src.res else None
            if (
                gsd_x is None
                or gsd_y is None
                or not math.isfinite(gsd_x)
                or not math.isfinite(gsd_y)
                or gsd_x <= 0.0
                or gsd_y <= 0.0
            ):
                errors.append(f"Invalid pixel resolution / GSD: ({gsd_x}, {gsd_y}).")

            # Band order, RGB, and explicit DSM detection
            has_rgb = False
            dsm_status = "not_applicable" if asset_role in {"dsm", "dtm"} else "missing"

            if asset_role == "orthomosaic":
                if band_count < 3:
                    errors.append(
                        f"Orthomosaic requires at least 3 bands (RGB), got {band_count}. "
                        "Upload single-band elevation rasters with asset_role='dsm' or 'dtm'."
                    )
                else:
                    first_three_ci = set(color_interp[:3])
                    if _RGB_COLOR_INTERPS.issubset(first_three_ci):
                        has_rgb = True
                    else:
                        # Many drone exports leave colorinterp undefined; accept with warning
                        has_rgb = True
                        if any(ci in {"undefined", "gray"} for ci in color_interp[:3]):
                            warnings.append(
                                f"RGB color interpretation is incomplete ({color_interp[:3]}); "
                                "assuming bands 1-3 correspond to R, G, B."
                            )
                        else:
                            warnings.append(
                                f"Unexpected band color interpretation for bands 1-3: {color_interp[:3]}."
                            )

                    # Distinguish an explicit elevation band from an alpha band
                    embedded_dsm_band: Optional[int] = None
                    for idx in range(4, band_count + 1):
                        b_desc = src.descriptions[idx - 1]
                        b_tags = src.tags(idx)
                        ci = color_interp[idx - 1] if idx - 1 < len(color_interp) else "undefined"
                        if ci == "alpha":
                            continue
                        if _has_elevation_hint(b_desc, b_tags):
                            embedded_dsm_band = idx
                            break

                    if embedded_dsm_band is not None:
                        dsm_status = "embedded"
                        warnings.append(
                            f"Band {embedded_dsm_band} appears to contain embedded elevation data; "
                            "verify vertical units and normalization before 4-channel AI inference."
                        )
                    else:
                        dsm_status = "missing"
                        if band_count == 4 and len(color_interp) >= 4 and color_interp[3] == "alpha":
                            warnings.append(
                                "4th band is an alpha mask, not a DSM. DSM status recorded as 'missing'; "
                                "4-channel AI inference is blocked until a valid, aligned DSM is paired."
                            )
                        elif band_count >= 4:
                            warnings.append(
                                f"Extra band(s) detected ({band_count} total) without elevation metadata. "
                                "DSM status recorded as 'missing'; pair an explicit DSM before AI inference."
                            )
                        else:
                            warnings.append(
                                "RGB-only orthomosaic accepted into Stage 1 with dsm_status='missing'. "
                                "Four-channel AI inference is blocked until a valid, aligned DSM is paired."
                            )

                if nodata is None:
                    warnings.append("Raster does not declare a nodata value.")
            else:
                # asset_role in ('dsm', 'dtm')
                if band_count != 1:
                    errors.append(
                        f"{asset_role.upper()} raster must have exactly 1 band, got {band_count}."
                    )
                if primary_dtype and primary_dtype not in _SUPPORTED_DSM_DTYPES:
                    errors.append(
                        f"{asset_role.upper()} raster dtype '{primary_dtype}' is unsupported; "
                        f"expected one of {sorted(_SUPPORTED_DSM_DTYPES)}."
                    )
                if nodata is None:
                    warnings.append(f"{asset_role.upper()} raster does not declare a nodata value.")

            has_valid_pixels, nodata_ratio = _sample_valid_pixels(src)
            if not has_valid_pixels:
                errors.append("Raster appears empty or contains only nodata/non-finite pixels.")

            if src.crs and src.crs.is_geographic:
                warnings.append(
                    f"Raster uses geographic CRS ({crs_str}) in degrees; "
                    "metric projected CRS (e.g., UTM zone for India) is recommended."
                )

            is_valid = len(errors) == 0
            if not is_valid:
                validation_status = "invalid"
            elif warnings:
                validation_status = "valid_with_warnings"
            else:
                validation_status = "valid"

            return RasterValidationReport(
                is_valid=is_valid,
                validation_status=validation_status,
                asset_role=asset_role,
                dsm_status=dsm_status,
                errors=errors,
                warnings=warnings,
                driver=driver,
                crs=crs_str,
                width=width,
                height=height,
                band_count=band_count,
                dtype=primary_dtype,
                dtypes=dtypes,
                gsd_x=gsd_x,
                gsd_y=gsd_y,
                nodata=nodata,
                bounds_native=bounds_native,
                bounds_wgs84=bounds_wgs84,
                transform=affine_vals,
                has_rgb=has_rgb,
                has_valid_pixels=has_valid_pixels,
                nodata_ratio_sample=nodata_ratio,
                band_descriptions=descriptions,
                color_interp=color_interp,
                tags=tags,
            )
    except RasterioIOError as exc:
        return RasterValidationReport(
            is_valid=False,
            validation_status="invalid",
            asset_role=asset_role,
            dsm_status="unknown",
            errors=[f"Corrupted or unreadable GeoTIFF: {exc}"],
        )


def _bounds_overlap_ratios(
    bounds_a: List[float],
    bounds_b: List[float],
) -> Tuple[float, float]:
    aw, as_, ae, an = bounds_a
    bw, bs, be, bn = bounds_b
    iw = max(0.0, min(ae, be) - max(aw, bw))
    ih = max(0.0, min(an, bn) - max(as_, bs))
    inter_area = iw * ih
    area_a = max(0.0, (ae - aw) * (an - as_))
    area_b = max(0.0, (be - bw) * (bn - bs))
    ratio_a = (inter_area / area_a) if area_a > 0 else 0.0
    ratio_b = (inter_area / area_b) if area_b > 0 else 0.0
    return ratio_a, ratio_b


def validate_dsm_alignment(
    ortho_meta: Dict[str, Any],
    dsm_meta: Dict[str, Any],
    *,
    max_resolution_ratio: float = 2.0,
) -> AlignmentReport:
    """Validates CRS, spatial overlap, resolution ratio, and pixel-grid alignment between ortho and DSM."""
    errors: List[str] = []
    warnings: List[str] = []

    ortho_crs = ortho_meta.get("crs")
    dsm_crs = dsm_meta.get("crs")
    crs_match = False
    if not ortho_crs or not dsm_crs:
        errors.append("Both orthomosaic and DSM must have valid CRS metadata.")
    else:
        try:
            crs_match = rasterio.crs.CRS.from_string(ortho_crs) == rasterio.crs.CRS.from_string(dsm_crs)
            if not crs_match:
                errors.append(
                    f"CRS mismatch between orthomosaic ({ortho_crs}) and DSM ({dsm_crs})."
                )
        except Exception as exc:
            errors.append(f"Failed to compare CRS values: {exc}")

    ortho_bounds = ortho_meta.get("bounds_wgs84")
    dsm_bounds = dsm_meta.get("bounds_wgs84")
    overlap_ortho = 0.0
    overlap_dsm = 0.0
    if not ortho_bounds or not dsm_bounds or len(ortho_bounds) != 4 or len(dsm_bounds) != 4:
        errors.append("Both orthomosaic and DSM must have valid WGS84 bounds.")
    else:
        overlap_ortho, overlap_dsm = _bounds_overlap_ratios(ortho_bounds, dsm_bounds)
        if overlap_ortho <= 0.0 or overlap_dsm <= 0.0:
            errors.append("DSM does not spatially overlap the orthomosaic.")
        elif overlap_ortho < 0.90:
            errors.append(
                f"DSM only covers {overlap_ortho * 100:.1f}% of the orthomosaic (minimum 90% required)."
            )
        elif overlap_ortho < 0.99:
            warnings.append(
                f"DSM covers {overlap_ortho * 100:.1f}% of the orthomosaic; edge pixels may lack elevation."
            )

    ortho_rx, ortho_ry = ortho_meta.get("gsd_x"), ortho_meta.get("gsd_y")
    dsm_rx, dsm_ry = dsm_meta.get("gsd_x"), dsm_meta.get("gsd_y")
    ratio_x: Optional[float] = None
    ratio_y: Optional[float] = None
    if all(isinstance(v, (int, float)) and v > 0 for v in (ortho_rx, ortho_ry, dsm_rx, dsm_ry)):
        ratio_x = max(float(dsm_rx) / float(ortho_rx), float(ortho_rx) / float(dsm_rx))
        ratio_y = max(float(dsm_ry) / float(ortho_ry), float(ortho_ry) / float(dsm_ry))
        if ratio_x > max_resolution_ratio or ratio_y > max_resolution_ratio:
            errors.append(
                f"DSM resolution ratio ({ratio_x:.2f}x, {ratio_y:.2f}x) exceeds "
                f"maximum allowed ratio ({max_resolution_ratio:.2f}x)."
            )
    else:
        errors.append("Both orthomosaic and DSM must have positive GSD values.")

    # Exact pixel-grid alignment check (informs whether resampling is needed in Phase C)
    pixel_grid_aligned = False
    if (
        crs_match
        and ortho_meta.get("width") == dsm_meta.get("width")
        and ortho_meta.get("height") == dsm_meta.get("height")
        and ortho_meta.get("transform")
        and dsm_meta.get("transform")
    ):
        t_o = ortho_meta["transform"]
        t_d = dsm_meta["transform"]
        if len(t_o) == 6 and len(t_d) == 6:
            pixel_grid_aligned = all(
                math.isclose(float(a), float(b), rel_tol=1e-6, abs_tol=1e-6)
                for a, b in zip(t_o, t_d)
            )
    if not pixel_grid_aligned and len(errors) == 0:
        warnings.append(
            "DSM is spatially compatible but not pixel-grid identical to the orthomosaic; "
            "resampling/reprojection to the orthomosaic grid is required during Stage 2 inference."
        )

    return AlignmentReport(
        is_aligned=len(errors) == 0,
        pixel_grid_aligned=pixel_grid_aligned,
        errors=errors,
        warnings=warnings,
        crs_match=crs_match,
        overlap_ratio_ortho=round(overlap_ortho, 4),
        overlap_ratio_dsm=round(overlap_dsm, 4),
        resolution_ratio_x=round(ratio_x, 4) if ratio_x is not None else None,
        resolution_ratio_y=round(ratio_y, 4) if ratio_y is not None else None,
    )


def select_cog_predictor(dtype: Optional[str]) -> str:
    """Selects optimal lossless DEFLATE predictor: 3 for floating-point, 2 for integer."""
    if dtype and dtype.lower() in _FLOAT_DTYPES:
        return "3"
    return "2"


def convert_to_cog(
    raw_path: str,
    cog_path: str,
    *,
    dtype: Optional[str] = None,
    blocksize: int = 512,
    num_threads: int = 2,
) -> str:
    """Converts a validated GeoTIFF to a Cloud-Optimized GeoTIFF.

    Uses the `gdal_translate` CLI when available (process-isolated memory in Docker
    workers) and falls back to `rasterio.shutil.copy(..., driver='COG')` which
    invokes the same underlying GDAL COG driver.
    Returns the engine name used ('gdal_translate' or 'rasterio_cog').
    """
    predictor = select_cog_predictor(dtype)
    gdal_bin = shutil.which("gdal_translate")

    try:
        if gdal_bin:
            gdal_cmd = [
                gdal_bin,
                "-of",
                "COG",
                "-co",
                "COMPRESS=DEFLATE",
                "-co",
                f"PREDICTOR={predictor}",
                "-co",
                "BIGTIFF=IF_SAFER",
                "-co",
                "OVERVIEWS=IGNORE_EXISTING",
                "-co",
                f"BLOCKSIZE={blocksize}",
                "-co",
                f"NUM_THREADS={num_threads}",
                raw_path,
                cog_path,
            ]
            logger.info("Running gdal_translate COG conversion", extra={"cmd": " ".join(gdal_cmd)})
            result = subprocess.run(gdal_cmd, check=True, capture_output=True, text=True)
            if result.stderr:
                logger.debug("gdal_translate stderr", extra={"stderr": result.stderr[:1000]})
            return "gdal_translate"

        logger.info("gdal_translate not on PATH; converting via rasterio GDAL COG driver")
        rio_copy(
            raw_path,
            cog_path,
            driver="COG",
            COMPRESS="DEFLATE",
            PREDICTOR=predictor,
            BIGTIFF="IF_SAFER",
            OVERVIEWS="IGNORE_EXISTING",
            BLOCKSIZE=str(blocksize),
            NUM_THREADS=str(num_threads),
        )
        return "rasterio_cog"
    except Exception:
        if os.path.exists(cog_path):
            try:
                os.remove(cog_path)
            except OSError:
                pass
        raise


def verify_cog_compliance(
    cog_path: str,
    *,
    expected_crs: Optional[str] = None,
    expected_width: Optional[int] = None,
    expected_height: Optional[int] = None,
    expected_band_count: Optional[int] = None,
    blocksize: int = 512,
) -> CogVerificationResult:
    """Verifies genuine COG structure, tiling, overviews, metadata preservation, and checksum."""
    errors: List[str] = []

    if not os.path.isfile(cog_path) or os.path.getsize(cog_path) == 0:
        return CogVerificationResult(
            is_compliant=False,
            errors=["Generated COG file is missing or empty."],
        )

    cog_size = os.path.getsize(cog_path)
    try:
        verify_tiff_header(cog_path)
    except ValueError as exc:
        return CogVerificationResult(
            is_compliant=False,
            cog_size_bytes=cog_size,
            errors=[str(exc)],
        )

    try:
        with rasterio.open(cog_path) as src:
            image_structure = src.tags(ns="IMAGE_STRUCTURE")
            layout = image_structure.get("LAYOUT")
            compression = image_structure.get("COMPRESSION")
            predictor = image_structure.get("PREDICTOR")
            block_shapes = [list(bs) for bs in src.block_shapes]
            is_tiled = bool(src.profile.get("tiled", False))
            overviews = [list(src.overviews(i)) for i in range(1, src.count + 1)]
            has_overviews = all(len(ov) > 0 for ov in overviews) if overviews else False

            crs_str = src.crs.to_string() if src.crs else None
            bounds_wgs84: Optional[List[float]] = None
            if src.crs:
                w, s, e, n = transform_bounds(
                    src.crs,
                    "EPSG:4326",
                    src.bounds.left,
                    src.bounds.bottom,
                    src.bounds.right,
                    src.bounds.top,
                    densify_pts=21,
                )
                if _is_valid_wgs84_bounds((w, s, e, n)):
                    bounds_wgs84 = [float(w), float(s), float(e), float(n)]
                else:
                    errors.append("COG output WGS84 bounds are invalid.")
            else:
                errors.append("COG output is missing CRS metadata.")

            if layout != "COG":
                errors.append(f"COG IMAGE_STRUCTURE LAYOUT is '{layout}', expected 'COG'.")

            if max(src.width, src.height) > blocksize and not is_tiled:
                errors.append(
                    f"COG output ({src.width}x{src.height}) is not internally tiled."
                )

            if max(src.width, src.height) > blocksize and not has_overviews:
                errors.append(
                    f"COG output ({src.width}x{src.height}) is missing required overviews."
                )

            if expected_crs and crs_str != expected_crs:
                errors.append(
                    f"COG CRS mismatch: expected '{expected_crs}', got '{crs_str}'."
                )
            if expected_width is not None and src.width != expected_width:
                errors.append(
                    f"COG width mismatch: expected {expected_width}, got {src.width}."
                )
            if expected_height is not None and src.height != expected_height:
                errors.append(
                    f"COG height mismatch: expected {expected_height}, got {src.height}."
                )
            if expected_band_count is not None and src.count != expected_band_count:
                errors.append(
                    f"COG band_count mismatch: expected {expected_band_count}, got {src.count}."
                )

            cog_sha256 = compute_sha256(cog_path) if not errors else None

            return CogVerificationResult(
                is_compliant=len(errors) == 0,
                errors=errors,
                layout=layout,
                compression=compression,
                predictor=predictor,
                is_tiled=is_tiled,
                block_shapes=block_shapes,
                has_overviews=has_overviews,
                overviews=overviews,
                cog_size_bytes=cog_size,
                cog_sha256=cog_sha256,
                crs=crs_str,
                width=src.width,
                height=src.height,
                band_count=src.count,
                dtype=src.dtypes[0] if src.dtypes else None,
                gsd_x=abs(float(src.res[0])) if src.res else None,
                gsd_y=abs(float(src.res[1])) if src.res else None,
                nodata=float(src.nodata) if src.nodata is not None else None,
                bounds_wgs84=bounds_wgs84,
                transform=list(src.transform)[:6],
            )
    except RasterioIOError as exc:
        return CogVerificationResult(
            is_compliant=False,
            cog_size_bytes=cog_size,
            errors=[f"Failed to open generated COG for verification: {exc}"],
        )
