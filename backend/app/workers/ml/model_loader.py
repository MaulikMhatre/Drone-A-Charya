from dataclasses import asdict, dataclass
import hashlib
import logging
import os
import threading
from typing import Dict, List, Optional, Tuple

import onnxruntime as ort

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_CHUNK_SIZE = 8 * 1024 * 1024
_REQUIRED_INPUT_CHANNELS = 4
_MIN_OUTPUT_HEADS = 4
_EXPECTED_OUTPUT_NAMES = ("parcel_logits", "bldg_logits", "edge_logits", "road_logits")


@dataclass(frozen=True)
class ModelInfo:
    model_path: str
    model_filename: str
    model_sha256: str
    input_name: str
    input_shape: List[object]
    input_type: str
    output_specs: List[Dict[str, object]]
    active_providers: List[str]
    custom_metadata: Dict[str, str]

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


_SESSION_LOCK = threading.Lock()
_SESSION: ort.InferenceSession | None = None
_MODEL_INFO: ModelInfo | None = None


def _compute_file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _candidate_model_paths() -> List[str]:
    settings = get_settings()
    primary = os.getenv("ONNX_MODEL_PATH", settings.onnx_model_path)
    fallback = os.getenv("ONNX_MODEL_FALLBACK_PATH", settings.onnx_model_fallback_path)

    candidates: List[str] = []
    for path in (primary, fallback):
        if path and path not in candidates and os.path.isfile(path):
            candidates.append(path)
    return candidates


def _resolve_intra_op_threads(is_cpu_only: bool) -> int:
    default_threads = "4" if is_cpu_only else "2"
    raw = os.getenv("ORT_INTRA_OP_THREADS", default_threads)
    try:
        requested = max(1, int(raw))
    except ValueError:
        requested = int(default_threads)
    cpu_count = os.cpu_count() or 1
    return max(1, min(requested, cpu_count))


def _validate_session_contract(session: ort.InferenceSession, model_path: str) -> ModelInfo:
    inputs = session.get_inputs()
    outputs = session.get_outputs()

    if len(inputs) != 1:
        raise ValueError(
            f"ONNX model {model_path} must declare exactly 1 input tensor, got {len(inputs)}."
        )

    inp = inputs[0]
    shape = list(inp.shape)
    if len(shape) != 4:
        raise ValueError(
            f"ONNX model {model_path} input '{inp.name}' must be 4D (N, C, H, W), got {shape}."
        )
    if isinstance(shape[1], int) and shape[1] != _REQUIRED_INPUT_CHANNELS:
        raise ValueError(
            f"ONNX model {model_path} input '{inp.name}' must expect {_REQUIRED_INPUT_CHANNELS} "
            f"channels (RGB + DSM), got {shape[1]}."
        )
    if inp.type not in {"tensor(float)", "tensor(float16)"}:
        raise ValueError(
            f"ONNX model {model_path} input '{inp.name}' has unsupported dtype '{inp.type}'."
        )

    if len(outputs) < _MIN_OUTPUT_HEADS:
        raise ValueError(
            f"ONNX model {model_path} must declare at least {_MIN_OUTPUT_HEADS} outputs, "
            f"got {len(outputs)}."
        )

    output_names = [o.name for o in outputs]
    for idx, expected_name in enumerate(_EXPECTED_OUTPUT_NAMES):
        if idx < len(output_names) and output_names[idx] != expected_name:
            logger.warning(
                "ONNX output name mismatch at index %d: expected '%s', got '%s'",
                idx,
                expected_name,
                output_names[idx],
                extra={"model_path": model_path},
            )

    meta = session.get_modelmeta()
    sha256 = _compute_file_sha256(model_path)
    expected_sha = os.getenv("ONNX_EXPECTED_SHA256", get_settings().onnx_expected_sha256)
    if expected_sha and sha256.lower() != expected_sha.strip().lower():
        raise ValueError(
            f"ONNX model SHA-256 mismatch for {model_path}: "
            f"expected {expected_sha.strip().lower()}, got {sha256}."
        )

    return ModelInfo(
        model_path=model_path,
        model_filename=os.path.basename(model_path),
        model_sha256=sha256,
        input_name=inp.name,
        input_shape=shape,
        input_type=inp.type,
        output_specs=[
            {"name": o.name, "shape": list(o.shape), "type": o.type}
            for o in outputs
        ],
        active_providers=list(session.get_providers()),
        custom_metadata=dict(meta.custom_metadata_map or {}),
    )


def _create_session(model_path: str) -> ort.InferenceSession:
    available = ort.get_available_providers()
    preferred = ["CUDAExecutionProvider", "CPUExecutionProvider"]
    provider_lists: List[List[str]] = []

    if "CUDAExecutionProvider" in available:
        provider_lists.append([p for p in preferred if p in available])
    provider_lists.append(["CPUExecutionProvider"])

    last_error: Optional[Exception] = None
    for providers in provider_lists:
        is_cpu_only = "CUDAExecutionProvider" not in providers
        session_options = ort.SessionOptions()
        session_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        session_options.intra_op_num_threads = _resolve_intra_op_threads(is_cpu_only)
        session_options.inter_op_num_threads = 1

        logger.info(
            "Loading ONNX model into singleton session",
            extra={
                "model_path": model_path,
                "requested_providers": providers,
                "intra_op_num_threads": session_options.intra_op_num_threads,
            },
        )
        try:
            return ort.InferenceSession(
                model_path,
                sess_options=session_options,
                providers=providers,
            )
        except Exception as exc:
            last_error = exc
            if not is_cpu_only:
                logger.warning(
                    "CUDA provider initialization failed; retrying CPUExecutionProvider",
                    extra={"model_path": model_path, "error": str(exc)},
                )
                continue
            raise

    assert last_error is not None
    raise last_error


def get_session() -> Tuple[ort.InferenceSession, str]:
    """Returns a process-wide singleton ONNX Runtime InferenceSession and model path.

    Tries primary model first; if loading or contract validation fails (e.g. broken
    FP16 graph), falls back to the secondary candidate automatically.
    """
    global _SESSION, _MODEL_INFO

    if _SESSION is not None and _MODEL_INFO is not None:
        return _SESSION, _MODEL_INFO.model_path

    with _SESSION_LOCK:
        if _SESSION is not None and _MODEL_INFO is not None:
            return _SESSION, _MODEL_INFO.model_path

        candidates = _candidate_model_paths()
        if not candidates:
            settings = get_settings()
            primary = os.getenv("ONNX_MODEL_PATH", settings.onnx_model_path)
            fallback = os.getenv("ONNX_MODEL_FALLBACK_PATH", settings.onnx_model_fallback_path)
            raise FileNotFoundError(
                f"Neither primary ONNX model ({primary}) nor fallback ({fallback}) exists."
            )

        errors: List[str] = []
        for candidate in candidates:
            try:
                session = _create_session(candidate)
                info = _validate_session_contract(session, candidate)
                _SESSION = session
                _MODEL_INFO = info
                logger.info(
                    "ONNX session initialized — active providers: %s",
                    info.active_providers,
                    extra=info.to_dict(),
                )
                return _SESSION, _MODEL_INFO.model_path
            except Exception as exc:
                logger.warning(
                    "Failed to load/validate ONNX candidate; trying next fallback",
                    extra={"model_path": candidate, "error": str(exc)},
                )
                errors.append(f"{candidate}: {exc}")

        raise RuntimeError(
            "Failed to load any ONNX model candidate. Errors: " + " | ".join(errors)
        )


def get_model_info() -> ModelInfo:
    """Returns verified metadata for the currently loaded ONNX model."""
    get_session()
    assert _MODEL_INFO is not None
    return _MODEL_INFO


def health_check() -> Dict[str, object]:
    """Lightweight runtime health check returning loaded model metadata."""
    info = get_model_info()
    return {
        "status": "ok",
        "ort_version": ort.__version__,
        **info.to_dict(),
    }


def reset_session() -> None:
    """Clears the cached singleton session (primarily for tests)."""
    global _SESSION, _MODEL_INFO
    with _SESSION_LOCK:
        _SESSION = None
        _MODEL_INFO = None
