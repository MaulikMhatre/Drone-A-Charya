"""Segmentation and parcel-geometry evaluation metrics (PyTorch-free).

Explicitly separates pixel-level segmentation quality from parcel-level
geometry quality as required for Stage 2 cadastral mapping evaluation.
"""

from dataclasses import asdict, dataclass
from typing import Dict, List, Optional, Sequence

import numpy as np
from shapely.geometry.base import BaseGeometry


@dataclass(frozen=True)
class PixelMetrics:
    iou: float
    dice: float
    precision: float
    recall: float
    boundary_f1: float
    tp: int
    fp: int
    fn: int

    def to_dict(self) -> Dict[str, float | int]:
        return asdict(self)


@dataclass(frozen=True)
class GeometryMetrics:
    matched_count: int
    pred_count: int
    gt_count: int
    object_precision: float
    object_recall: float
    object_f1: float
    mean_iou: float
    mean_boundary_displacement: Optional[float]
    median_boundary_displacement: Optional[float]
    p95_boundary_displacement: Optional[float]

    def to_dict(self) -> Dict[str, float | int | None]:
        return asdict(self)


def _dilate_binary(mask: np.ndarray, radius: int) -> np.ndarray:
    """Simple pure-NumPy square binary dilation with zero scipy dependency."""
    if radius <= 0:
        return mask.astype(bool)
    h, w = mask.shape
    padded = np.pad(mask.astype(bool), radius, mode="constant", constant_values=False)
    out = np.zeros((h, w), dtype=bool)
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            y0 = radius + dy
            x0 = radius + dx
            out |= padded[y0 : y0 + h, x0 : x0 + w]
    return out


def _extract_boundary(mask: np.ndarray) -> np.ndarray:
    b = mask.astype(bool)
    if not b.any():
        return np.zeros_like(b, dtype=bool)
    padded = np.pad(b, 1, mode="constant", constant_values=False)
    interior = (
        padded[1:-1, 1:-1]
        & padded[:-2, 1:-1]
        & padded[2:, 1:-1]
        & padded[1:-1, :-2]
        & padded[1:-1, 2:]
    )
    return b & (~interior)


def _safe_ratio(num: float, den: float, empty_value: float = 0.0) -> float:
    if den <= 0.0:
        return empty_value
    return float(num) / float(den)


def evaluate_pixel_mask(
    pred_mask: np.ndarray,
    gt_mask: np.ndarray,
    *,
    boundary_tolerance_px: int = 2,
) -> PixelMetrics:
    """Computes IoU, Dice, Precision, Recall, and dilated Boundary F1 for binary masks."""
    if pred_mask.shape != gt_mask.shape:
        raise ValueError(
            f"Mask shape mismatch: pred={pred_mask.shape}, gt={gt_mask.shape}."
        )

    pred = pred_mask.astype(bool)
    gt = gt_mask.astype(bool)

    tp = int(np.logical_and(pred, gt).sum())
    fp = int(np.logical_and(pred, ~gt).sum())
    fn = int(np.logical_and(~pred, gt).sum())

    if tp == 0 and fp == 0 and fn == 0:
        return PixelMetrics(
            iou=1.0,
            dice=1.0,
            precision=1.0,
            recall=1.0,
            boundary_f1=1.0,
            tp=0,
            fp=0,
            fn=0,
        )

    iou = _safe_ratio(tp, tp + fp + fn)
    dice = _safe_ratio(2 * tp, 2 * tp + fp + fn)
    precision = _safe_ratio(tp, tp + fp)
    recall = _safe_ratio(tp, tp + fn)

    pred_b = _extract_boundary(pred)
    gt_b = _extract_boundary(gt)
    pred_b_sum = int(pred_b.sum())
    gt_b_sum = int(gt_b.sum())
    if pred_b_sum == 0 and gt_b_sum == 0:
        bf1 = 1.0
    elif pred_b_sum == 0 or gt_b_sum == 0:
        bf1 = 0.0
    else:
        gt_dil = _dilate_binary(gt_b, boundary_tolerance_px)
        pred_dil = _dilate_binary(pred_b, boundary_tolerance_px)
        b_prec = float(np.logical_and(pred_b, gt_dil).sum()) / float(pred_b_sum)
        b_rec = float(np.logical_and(gt_b, pred_dil).sum()) / float(gt_b_sum)
        bf1 = _safe_ratio(2.0 * b_prec * b_rec, b_prec + b_rec)

    return PixelMetrics(
        iou=round(iou, 4),
        dice=round(dice, 4),
        precision=round(precision, 4),
        recall=round(recall, 4),
        boundary_f1=round(bf1, 4),
        tp=tp,
        fp=fp,
        fn=fn,
    )


def evaluate_multiclass_masks(
    pred_masks: Dict[str, np.ndarray],
    gt_masks: Dict[str, np.ndarray],
    *,
    boundary_tolerance_px: int = 2,
) -> Dict[str, object]:
    """Evaluates each class independently plus macro-averaged pixel metrics."""
    classes = sorted(set(pred_masks.keys()) | set(gt_masks.keys()))
    per_class: Dict[str, Dict[str, float | int]] = {}
    for cls in classes:
        if cls not in pred_masks or cls not in gt_masks:
            raise ValueError(f"Class '{cls}' missing from pred_masks or gt_masks.")
        per_class[cls] = evaluate_pixel_mask(
            pred_masks[cls],
            gt_masks[cls],
            boundary_tolerance_px=boundary_tolerance_px,
        ).to_dict()

    if not per_class:
        macro = {"iou": 0.0, "dice": 0.0, "precision": 0.0, "recall": 0.0, "boundary_f1": 0.0}
    else:
        n = float(len(per_class))
        macro = {
            key: round(sum(float(m[key]) for m in per_class.values()) / n, 4)
            for key in ("iou", "dice", "precision", "recall", "boundary_f1")
        }

    return {"per_class": per_class, "macro": macro}


def _geometry_iou(a: BaseGeometry, b: BaseGeometry) -> float:
    if a.is_empty or b.is_empty:
        return 0.0
    union_area = a.union(b).area
    if union_area <= 0.0:
        return 0.0
    return float(a.intersection(b).area / union_area)


def _sample_boundary_displacement(
    pred_geom: BaseGeometry,
    gt_geom: BaseGeometry,
    *,
    samples: int = 64,
) -> float:
    """Symmetric average boundary distance in the input geometries' CRS units (use projected meters!)."""
    pb = pred_geom.boundary
    gb = gt_geom.boundary
    if pb.is_empty or gb.is_empty or pb.length <= 0.0 or gb.length <= 0.0:
        return float(pb.hausdorff_distance(gb))

    dists: List[float] = []
    for t in np.linspace(0.0, 1.0, samples, endpoint=False):
        dists.append(float(pb.interpolate(t, normalized=True).distance(gb)))
        dists.append(float(gb.interpolate(t, normalized=True).distance(pb)))
    return float(np.mean(dists)) if dists else 0.0


def evaluate_parcel_geometries(
    pred_geoms: Sequence[BaseGeometry],
    gt_geoms: Sequence[BaseGeometry],
    *,
    iou_threshold: float = 0.5,
) -> GeometryMetrics:
    """Evaluates parcel/object-level geometry quality in a projected metric CRS.

    Uses greedy highest-IoU 1-to-1 matching between predicted and reference polygons.
    """
    preds = [g for g in pred_geoms if g is not None and not g.is_empty]
    gts = [g for g in gt_geoms if g is not None and not g.is_empty]

    if not preds and not gts:
        return GeometryMetrics(
            matched_count=0,
            pred_count=0,
            gt_count=0,
            object_precision=1.0,
            object_recall=1.0,
            object_f1=1.0,
            mean_iou=1.0,
            mean_boundary_displacement=0.0,
            median_boundary_displacement=0.0,
            p95_boundary_displacement=0.0,
        )

    candidates: List[tuple[float, int, int]] = []
    for pi, pg in enumerate(preds):
        for gi, gg in enumerate(gts):
            score = _geometry_iou(pg, gg)
            if score >= iou_threshold:
                candidates.append((score, pi, gi))
    candidates.sort(reverse=True, key=lambda item: item[0])

    used_preds: set[int] = set()
    used_gts: set[int] = set()
    matched_ious: List[float] = []
    displacements: List[float] = []

    for score, pi, gi in candidates:
        if pi in used_preds or gi in used_gts:
            continue
        used_preds.add(pi)
        used_gts.add(gi)
        matched_ious.append(score)
        displacements.append(_sample_boundary_displacement(preds[pi], gts[gi]))

    matched = len(matched_ious)
    precision = _safe_ratio(matched, len(preds))
    recall = _safe_ratio(matched, len(gts))
    f1 = _safe_ratio(2.0 * precision * recall, precision + recall)
    mean_iou = float(np.mean(matched_ious)) if matched_ious else 0.0

    if displacements:
        arr = np.asarray(displacements, dtype=np.float64)
        mean_d = round(float(arr.mean()), 4)
        med_d = round(float(np.median(arr)), 4)
        p95_d = round(float(np.percentile(arr, 95)), 4)
    else:
        mean_d = med_d = p95_d = None

    return GeometryMetrics(
        matched_count=matched,
        pred_count=len(preds),
        gt_count=len(gts),
        object_precision=round(precision, 4),
        object_recall=round(recall, 4),
        object_f1=round(f1, 4),
        mean_iou=round(mean_iou, 4),
        mean_boundary_displacement=mean_d,
        median_boundary_displacement=med_d,
        p95_boundary_displacement=p95_d,
    )
