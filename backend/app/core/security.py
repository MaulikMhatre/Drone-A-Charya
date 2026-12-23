"""Minimal server-verified HS256 JWT authentication and part-scoped RBAC.

Uses Python standard library HMAC-SHA256 so zero extra packages are required.
Never trusts client-supplied editor IDs. Requires AUTH_SECRET_KEY to be set in
the environment (no hardcoded secret).
"""

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import time
from typing import FrozenSet, Iterable, Optional

from fastapi import Depends, HTTPException, Request, status

from app.core.config import get_settings

ALLOWED_ROLES = frozenset({"viewer", "editor", "verifier", "admin"})
EDITOR_ROLES = frozenset({"editor", "verifier", "admin"})
PUBLISHER_ROLES = frozenset({"verifier", "admin"})


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    role: str
    # None means unrestricted (only permitted for 'admin' role).
    # Empty frozenset denies all village-part scopes.
    allowed_part_ids: Optional[FrozenSet[str]] = frozenset()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode((segment + padding).encode("ascii"))


def create_access_token(
    *,
    user_id: str,
    role: str,
    secret_key: str,
    allowed_part_ids: Optional[Iterable[str]] = None,
    ttl_seconds: int = 3600,
) -> str:
    """Signs a compact HS256 JWT for testing, CLI tooling, or auth service integration."""
    if not secret_key:
        raise ValueError("secret_key must be non-empty.")
    if role not in ALLOWED_ROLES:
        raise ValueError(f"Invalid role '{role}'. Must be one of {sorted(ALLOWED_ROLES)}.")
    if allowed_part_ids is None and role != "admin":
        raise ValueError("Only 'admin' tokens may omit allowed_part_ids wildcard scope.")

    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": user_id,
        "role": role,
        "iat": now,
        "exp": now + int(ttl_seconds),
        "allowed_part_ids": None if allowed_part_ids is None else sorted(set(allowed_part_ids)),
    }

    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(secret_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"


def verify_access_token(token: str, secret_key: str) -> AuthenticatedUser:
    """Verifies HS256 signature, expiry, role, and administrative scope claims."""
    if not secret_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is not configured on this server (missing AUTH_SECRET_KEY).",
        )

    parts = token.strip().split(".")
    if len(parts) != 3:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed authentication token.",
        )

    header_b64, payload_b64, sig_b64 = parts
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = _b64url_encode(
        hmac.new(secret_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig_b64, expected_sig):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token signature.",
        )

    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token encoding.",
        ) from exc

    if header.get("alg") != "HS256":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unsupported token signing algorithm.",
        )

    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or int(exp) <= int(time.time()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has expired.",
        )

    user_id = payload.get("sub")
    role = payload.get("role")
    if not isinstance(user_id, str) or not user_id.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token is missing subject (sub).",
        )
    if role not in ALLOWED_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authentication token carries an unauthorized role.",
        )

    raw_parts = payload.get("allowed_part_ids")
    if raw_parts is None:
        if role != "admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Non-admin token must declare explicit allowed_part_ids scope.",
            )
        allowed_parts: Optional[FrozenSet[str]] = None
    elif isinstance(raw_parts, list) and all(isinstance(p, str) for p in raw_parts):
        allowed_parts = frozenset(raw_parts)
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid allowed_part_ids claim.",
        )

    return AuthenticatedUser(
        user_id=user_id.strip(),
        role=role,
        allowed_part_ids=allowed_parts,
    )


def get_current_user(request: Request) -> AuthenticatedUser:
    settings = get_settings()
    if not settings.auth_secret_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is not configured on this server (missing AUTH_SECRET_KEY).",
        )

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = auth_header[7:].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Empty Bearer authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return verify_access_token(token, settings.auth_secret_key)


def require_editor(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    if user.role not in EDITOR_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Edit permission requires role: editor, verifier, or admin.",
        )
    return user


def require_publisher(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    if user.role not in PUBLISHER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Publication permission requires role: verifier or admin.",
        )
    return user


def ensure_part_access(user: AuthenticatedUser, part_id: str) -> None:
    """Enforces village-part administrative scope on the server side."""
    if user.role == "admin" and user.allowed_part_ids is None:
        return
    if user.allowed_part_ids is not None and part_id in user.allowed_part_ids:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"User is not authorized to access village part '{part_id}'.",
    )
