"""PyTorch-free preprocessing, DSM alignment, probability stitching, and vectorization helpers."""

from dataclasses import asdict, dataclass
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

import numpy as np
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.features import geometry_mask, shapes
from rasterio.transform import Affine
from rasterio.warp import reproject, transform_bounds, transform_geom
from rasterio.windows import Window, bounds as window_bounds, from_bounds as window_from_bounds, intersection as window_intersection
from shapely.geometry import MultiPolygon, Polygon, mapping, shape
from shapely.ops import unary_union

_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape((3, 1, 1))
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape((3, 1, 1))
_ELEVATION_KEYWORDS = ("dsm", "dem", "dtm", "elev", "elevation", "height", "surface", "terrain")


@dataclass(frozen=True)
class PreprocessingConfig:
    rgb_mode: str = "unit_scale"  # unit_scale | imagenet
    dsm_mode: str = "global_minmax"  # global_minmax | tile_minmax | fixed_range
    dsm_min: Optional[float] = None
    dsm_max: Optional[float] = None
    stitching_mode: str = "blend"  # blend | interior_crop
    normalization_verified_against_training: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def routing_tier(score: float) -> str:
    """Single shared routing tier threshold used across inference and QA."""
    if score >= 0.85:
        return "HIGH"
    if score >= 0.60:
        return "MEDIUM"
    return "LOW"


def sigmoid(logits: np.ndarray) -> np.ndarray:
    clipped = np.clip(logits.astype(np.float32, copy=False), -20.0, 20.0)
    return 1.0 / (1.0 + np.exp(-clipped))


def find_embedded_dsm_band(src) -> Optional[int]:
    """Returns 1-based band index if ortho contains an explicitly labeled elevation band >= 4."""
    if src.count < 4:
        return None
    color_interp = [ci.name for ci in src.colorinterp]
    for idx in range(4, src.count + 1):
        ci = color_interp[idx - 1] if idx - 1 < len(color_interp) else "undefined"
        if ci == "alpha":
            continue
        desc = src.descriptions[idx - 1] or ""
        tags = src.tags(idx) or {}
        parts = [desc] + [str(tags.get(k, "")) for k in ("DESCRIPTION", "NAME", "BAND_NAME", "LAYER_NAME", "TYPE")]
        combined = " ".join(parts).lower()
        if any(keyword in combined for keyword in _ELEVATION_KEYWORDS):
            return idx
    return None


def normalize_rgb(rgb: np.ndarray, mode: str = "unit_scale") -> np.ndarray:
    arr = rgb.astype(np.float32)
    if rgb.dtype == np.uint8:
        arr /= 255.0
    elif rgb.dtype == np.uint16:
        arr /= 65535.0
    else:
        max_val = float(np.nanmax(arr)) if arr.size else 0.0
        if max_val > 1.0:
            arr /= max_val
    arr = np.clip(np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0)
    if mode == "imagenet":
        arr = (arr - _IMAGENET_MEAN) / _IMAGENET_STD
    elif mode != "unit_scale":
        raise ValueError(f"Unsupported rgb normalization mode: '{mode}'.")
    return arr.astype(np.float32, copy=False)


def estimate_global_dsm_stats(
    dsm_src,
    *,
    band_index: int = 1,
    max_sample_dim: int = 512,
) -> Tuple[float, float]:
    """Estimates robust global min/max elevation over a lightweight decimated read."""
    out_h = min(max_sample_dim, dsm_src.height)
    out_w = min(max_sample_dim, dsm_src.width)
    arr = dsm_src.read(
        indexes=band_index,
        out_shape=(out_h, out_w),
        resampling=Resampling.bilinear,
        masked=True,
    )
    vals = np.asarray(arr.compressed(), dtype=np.float32)
    vals = vals[np.isfinite(vals)]
    if vals.size == 0:
        return 0.0, 0.0
    return float(vals.min()), float(vals.max())


def normalize_dsm(
    dsm: np.ndarray,
    *,
    mode: str = "global_minmax",
    global_min: Optional[float] = None,
    global_max: Optional[float] = None,
    nodata: Optional[float] = None,
) -> np.ndarray:
    arr = dsm.astype(np.float32, copy=True)
    invalid_mask = ~np.isfinite(arr)
    if nodata is not None and math.isfinite(nodata):
        invalid_mask |= np.isclose(arr, float(nodata))

    valid_vals = arr[~invalid_mask]
    if valid_vals.size == 0:
        return np.zeros_like(arr, dtype=np.float32)

    if mode in {"global_minmax", "fixed_range"} and global_min is not None and global_max is not None:
        lo, hi = float(global_min), float(global_max)
    else:
        lo, hi = float(valid_vals.min()), float(valid_vals.max())

    if hi - lo > 1e-6:
        out = np.clip((arr - lo) / (hi - lo), 0.0, 1.0)
    else:
        out = np.zeros_like(arr, dtype=np.float32)

    out[invalid_mask] = 0.0
    return out.astype(np.float32, copy=False)


def datasets_share_grid(ortho_src, dsm_src) -> bool:
    if ortho_src.crs is None or dsm_src.crs is None:
        return False
    if ortho_src.crs != dsm_src.crs:
        return False
    if ortho_src.width != dsm_src.width or ortho_src.height != dsm_src.height:
        return False
    return all(
        math.isclose(float(a), float(b), rel_tol=1e-6, abs_tol=1e-6)
        for a, b in zip(list(ortho_src.transform)[:6], list(dsm_src.transform)[:6])
    )


def _utm_crs_for_lonlat(lon: float, lat: float) -> CRS:
    zone = int(math.floor((lon + 180.0) / 6.0)) + 1
    zone = max(1, min(60, zone))
    epsg = (32600 + zone) if lat >= 0.0 else (32700 + zone)
    return CRS.from_epsg(epsg)


def resolve_metric_crs(src_crs, bounds: Optional[Tuple[float, float, float, float]] = None) -> CRS:
    """Returns a local projected metric CRS suitable for true area calculations.

    Preserves native projected metric CRS except Web Mercator (EPSG:3857), which
    distorts area by 1/cos^2(lat). Geographic CRS (e.g. EPSG:4326) and EPSG:3857
    are mapped to the appropriate local UTM zone from the raster/feature bounds.
    """
    crs_obj = src_crs if isinstance(src_crs, CRS) else CRS.from_user_input(src_crs)
    epsg = crs_obj.to_epsg()
    if crs_obj.is_projected and epsg != 3857:
        return crs_obj
    if bounds is not None:
        west, south, east, north = transform_bounds(crs_obj, "EPSG:4326", *bounds, densify_pts=11)
        return _utm_crs_for_lonlat((west + east) / 2.0, (south + north) / 2.0)
    # Fallback requires caller bounds for accurate zone; default safely to India UTM 43N only if missing
    return CRS.from_epsg(32643)


def compute_metric_area_sqm(geom, src_crs) -> float:
    """Computes polygon area in true square meters regardless of source CRS (4326/3857/UTM)."""
    if geom is None or geom.is_empty:
        return 0.0
    metric_crs = resolve_metric_crs(src_crs, bounds=geom.bounds)
    src_obj = src_crs if isinstance(src_crs, CRS) else CRS.from_user_input(src_crs)
    if src_obj == metric_crs:
        return float(geom.area)
    projected = transform_geom(src_obj, metric_crs, mapping(geom), precision=6)
    return float(shape(projected).area)


def estimate_metric_pixel_area(src_crs, bounds: Tuple[float, float, float, float], width: int, height: int) -> float:
    """Estimates mean ground area per pixel in square meters across `bounds`."""
    if width <= 0 or height <= 0:
        return 0.0
    metric_crs = resolve_metric_crs(src_crs, bounds=bounds)
    src_obj = src_crs if isinstance(src_crs, CRS) else CRS.from_user_input(src_crs)
    if src_obj == metric_crs:
        mw = abs(float(bounds[2]) - float(bounds[0]))
        mh = abs(float(bounds[3]) - float(bounds[1]))
    else:
        mw_left, mh_bot, mw_right, mh_top = transform_bounds(src_obj, metric_crs, *bounds, densify_pts=11)
        mw = abs(mw_right - mw_left)
        mh = abs(mh_top - mh_bot)
    return (mw * mh) / float(width * height)


def read_aligned_dsm_window(
    dsm_src,
    ortho_src,
    ortho_window: Window,
    *,
    band_index: int = 1,
    share_grid: Optional[bool] = None,
    resample_pad_px: int = 4,
) -> np.ndarray:
    """Reads DSM aligned pixel-for-pixel to `ortho_window` using bounded windowed reprojection.

    Never reads the entire DSM raster into memory inside tile loops.
    """
    win_h = int(ortho_window.height)
    win_w = int(ortho_window.width)
    same_grid = datasets_share_grid(ortho_src, dsm_src) if share_grid is None else share_grid

    if same_grid:
        return dsm_src.read(indexes=[band_index], window=ortho_window).astype(np.float32)

    dst_transform = ortho_src.window_transform(ortho_window)
    dst_nodata = float(dsm_src.nodata) if dsm_src.nodata is not None else np.nan
    dest = np.full((1, win_h, win_w), dst_nodata, dtype=np.float32)

    # Project target tile bounds into DSM CRS so we only read the intersecting buffered region
    ortho_win_bounds = window_bounds(ortho_window, ortho_src.transform)
    if ortho_src.crs == dsm_src.crs:
        dsm_req_bounds = ortho_win_bounds
    else:
        dsm_req_bounds = transform_bounds(
            ortho_src.crs,
            dsm_src.crs,
            *ortho_win_bounds,
            densify_pts=21,
        )

    raw_win = window_from_bounds(*dsm_req_bounds, transform=dsm_src.transform)
    col_off = math.floor(raw_win.col_off) - resample_pad_px
    row_off = math.floor(raw_win.row_off) - resample_pad_px
    col_end = math.ceil(raw_win.col_off + raw_win.width) + resample_pad_px
    row_end = math.ceil(raw_win.row_off + raw_win.height) + resample_pad_px
    padded_win = Window(
        col_off=col_off,
        row_off=row_off,
        width=max(0, col_end - col_off),
        height=max(0, row_end - row_off),
    )
    full_win = Window(col_off=0, row_off=0, width=dsm_src.width, height=dsm_src.height)
    try:
        src_win = window_intersection(padded_win, full_win)
    except Exception:
        return dest

    if src_win.width <= 0 or src_win.height <= 0:
        return dest

    src_arr = dsm_src.read(indexes=band_index, window=src_win)
    src_win_transform = dsm_src.window_transform(src_win)

    reproject(
        source=src_arr,
        destination=dest[0],
        src_transform=src_win_transform,
        src_crs=dsm_src.crs,
        src_nodata=dsm_src.nodata,
        dst_transform=dst_transform,
        dst_crs=ortho_src.crs,
        dst_nodata=dst_nodata,
        resampling=Resampling.bilinear,
    )
    return dest


def is_nodata_tile(
    raw_rgb: np.ndarray,
    *,
    nodata_value: Optional[float] = None,
    valid_mask: Optional[np.ndarray] = None,
) -> bool:
    """Returns True when a tile contains zero valid pixels."""
    if raw_rgb.size == 0:
        return True
    if valid_mask is not None:
        return int(valid_mask.sum()) == 0
    if nodata_value is not None and math.isfinite(nodata_value):
        if np.all(np.isclose(raw_rgb, nodata_value)):
            return True
    if np.issubdtype(raw_rgb.dtype, np.floating):
        return not bool(np.isfinite(raw_rgb).any())
    return False


def cast_tile_for_model(tile_f32: np.ndarray, input_type: str) -> np.ndarray:
    """Casts (1, 4, H, W) float32 tensor to the exact dtype declared by the ONNX model."""
    if input_type == "tensor(float16)":
        return tile_f32.astype(np.float16, copy=False)
    return tile_f32.astype(np.float32, copy=False)


def validate_model_outputs(
    outputs: Sequence[np.ndarray],
    *,
    required_indices: Sequence[int],
    expected_h: int,
    expected_w: int,
    validate_all_outputs: bool = False,
) -> None:
    """Verifies ONNX outputs exist, match expected spatial dimensions, and are finite.

    When `validate_all_outputs=True`, also validates any additional declared heads
    (e.g. edge_logits, landuse_logits, tangent) so silent NaN/Inf corruptions are caught.
    """
    max_idx = max(required_indices)
    if len(outputs) <= max_idx:
        raise ValueError(
            f"ONNX model returned {len(outputs)} outputs, but head index {max_idx} is required."
        )
    indices_to_check = list(range(len(outputs))) if validate_all_outputs else list(required_indices)
    for idx in indices_to_check:
        arr = outputs[idx]
        if arr.ndim != 4 or arr.shape[2] != expected_h or arr.shape[3] != expected_w:
            raise ValueError(
                f"ONNX output[{idx}] has unexpected shape {arr.shape}; "
                f"expected (N, C, {expected_h}, {expected_w})."
            )
        if not np.isfinite(arr).all():
            raise ValueError(f"ONNX output[{idx}] contains NaN or Inf values.")


def window_starts(length: int, tile_size: int, stride: int) -> List[int]:
    if tile_size <= 0 or stride <= 0:
        raise ValueError("tile_size and stride must be positive integers.")
    if length <= tile_size:
        return [0]
    starts = list(range(0, length - tile_size + 1, stride))
    if starts[-1] + tile_size < length:
        starts.append(length - tile_size)
    return starts


def build_blend_weights(tile_size: int, overlap: int) -> np.ndarray:
    """Creates smooth 2D raised-cosine feather weights peaking at 1.0 in tile interior."""
    if overlap <= 0:
        return np.ones((tile_size, tile_size), dtype=np.float32)

    ramp_len = max(1, min(overlap, tile_size // 2))
    axis = np.ones(tile_size, dtype=np.float32)
    # Cosine taper from 0.1 -> 1.0 so edge pixels still contribute when uncovered
    taper = 0.1 + 0.9 * (0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, ramp_len, dtype=np.float32)))
    axis[:ramp_len] = taper
    axis[-ramp_len:] = taper[::-1]
    return np.outer(axis, axis).astype(np.float32)


class ProbabilityStitcher:
    """Weighted probability accumulator for seamless overlapping-tile inference."""

    def __init__(self, height: int, width: int, head_names: Sequence[str]) -> None:
        self.height = height
        self.width = width
        self.head_names = list(head_names)
        self._weight_sum = np.zeros((height, width), dtype=np.float32)
        self._prob_sum: Dict[str, np.ndarray] = {
            name: np.zeros((height, width), dtype=np.float32) for name in self.head_names
        }

    def add_tile(
        self,
        *,
        row_off: int,
        col_off: int,
        win_h: int,
        win_w: int,
        weights: np.ndarray,
        head_probs: Dict[str, np.ndarray],
    ) -> None:
        w = weights[:win_h, :win_w]
        r_slice = slice(row_off, row_off + win_h)
        c_slice = slice(col_off, col_off + win_w)
        self._weight_sum[r_slice, c_slice] += w
        for name in self.head_names:
            self._prob_sum[name][r_slice, c_slice] += head_probs[name][:win_h, :win_w] * w

    def finalize_head(self, name: str) -> np.ndarray:
        out = np.zeros((self.height, self.width), dtype=np.float32)
        mask = self._weight_sum > 0.0
        np.divide(self._prob_sum[name], self._weight_sum, out=out, where=mask)
        return out


def _compute_polygon_confidence(
    probs: np.ndarray,
    geom_dict: Dict[str, Any],
    transform: Affine,
) -> float:
    """Computes per-polygon mean probability over the exact pixels inside `geom_dict`."""
    try:
        inside = geometry_mask(
            [geom_dict],
            out_shape=probs.shape,
            transform=transform,
            invert=True,
        )
        vals = probs[inside]
        if vals.size == 0:
            return 0.0
        mean_val = float(vals.mean())
        return round(max(0.0, min(1.0, mean_val)), 3)
    except Exception:
        return 0.0


def extract_mask_polygons(
    probs: np.ndarray,
    *,
    feature_type: str,
    threshold: float,
    min_pixel_area: int,
    transform: Affine,
    src_crs,
    pixel_area: float,
    simplify_tol: float,
    part_id: str,
    job_id: str,
    processing_run_id: Optional[str] = None,
    min_area_sqm: Optional[float] = None,
) -> List[Tuple[str, str, str, Optional[str], str, str, str, float, str]]:
    """Polygonizes a probability map into validated WGS84 MultiPolygons with metric area filtering."""
    if src_crs is None:
        raise ValueError("Cannot polygonize raster without valid CRS metadata.")

    mask = (probs >= threshold).astype(np.uint8)
    if mask.max() == 0:
        return []

    effective_min_sqm = float(min_area_sqm) if min_area_sqm is not None else float(min_pixel_area * pixel_area)
    rows: List[Tuple[str, str, str, Optional[str], str, str, str, float, str]] = []

    for geom_dict, value in shapes(mask, mask=mask == 1, transform=transform):
        if value != 1:
            continue

        geom = shape(geom_dict)
        if not geom.is_valid:
            geom = geom.buffer(0)
        if geom.is_empty:
            continue

        area_sqm = compute_metric_area_sqm(geom, src_crs)
        if area_sqm < effective_min_sqm:
            continue

        conf = _compute_polygon_confidence(probs, geom_dict, transform)
        tier = routing_tier(conf)

        geom = geom.simplify(simplify_tol, preserve_topology=True)
        if not geom.is_valid:
            geom = geom.buffer(0)
        if geom.is_empty:
            continue

        if isinstance(geom, Polygon):
            geom = MultiPolygon([geom])
        elif not isinstance(geom, MultiPolygon):
            polys = [g for g in getattr(geom, "geoms", []) if isinstance(g, Polygon)]
            if not polys:
                continue
            geom = MultiPolygon(polys)

        geom_wgs84 = transform_geom(src_crs, "EPSG:4326", mapping(geom), precision=7)
        wgs84_shape = shape(geom_wgs84)
        if not wgs84_shape.is_valid:
            wgs84_shape = wgs84_shape.buffer(0)
        if wgs84_shape.is_empty:
            continue

        if isinstance(wgs84_shape, Polygon):
            wgs84_shape = MultiPolygon([wgs84_shape])
        elif not isinstance(wgs84_shape, MultiPolygon):
            merged = unary_union(wgs84_shape)
            if isinstance(merged, Polygon):
                wgs84_shape = MultiPolygon([merged])
            elif isinstance(merged, MultiPolygon):
                wgs84_shape = merged
            else:
                continue

        rows.append(
            (
                str(uuid4()),
                part_id,
                job_id,
                processing_run_id,
                feature_type,
                "MAP_1_AI",
                wgs84_shape.wkt,
                conf,
                tier,
            )
        )

    return rows
