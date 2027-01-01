"""Server-managed session authentication, CSRF protection, and multi-tenant RBAC.

Browser sessions use opaque 256-bit CSPRNG tokens stored only as SHA-256 digests
in PostgreSQL `auth_sessions`, delivered via `HttpOnly`, `SameSite=Lax` (and
`Secure` in production) cookies with double-submit `X-CSRF-Token` validation on
state-changing requests.

Internal CLI/test scripts may still use server-signed HS256 Bearer tokens when
AUTH_SECRET_KEY is configured; the browser UI must never store tokens in
localStorage/sessionStorage or expose pasted-JWT login.
"""

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import secrets
import time
from typing import FrozenSet, Iterable, Optional
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.session import get_db

# Canonical 4-role RBAC hierarchy (plus legacy JWT aliases mapped transparently)
CANONICAL_ROLES = frozenset({"viewer", "gis_analyst", "project_manager", "admin"})
ALLOWED_ROLES = CANONICAL_ROLES | frozenset({"editor", "verifier"})

_LEGACY_ROLE_MAP = {
    "editor": "gis_analyst",
    "verifier": "project_manager",
}

ROLE_PERMISSIONS = {
    "viewer": frozenset({"project:read", "imagery:read", "feature:read", "reconciliation:read"}),
    "gis_analyst": frozenset(
        {
            "project:read",
            "imagery:read",
            "feature:read",
            "feature:edit",
            "topology:run",
            "reconciliation:read",
            "reconciliation:review",
        }
    ),
    "project_manager": frozenset(
        {
            "project:read",
            "project:manage",
            "imagery:read",
            "imagery:upload",
            "processing:run",
            "feature:read",
            "feature:edit",
            "topology:run",
            "reconciliation:read",
            "reconciliation:review",
            "publication:manage",
            "reference:manage",
        }
    ),
    "admin": frozenset(
        {
            "project:read",
            "project:manage",
            "imagery:read",
            "imagery:upload",
            "processing:run",
            "feature:read",
            "feature:edit",
            "topology:run",
            "reconciliation:read",
            "reconciliation:review",
            "publication:manage",
            "reference:manage",
            "org:manage",
            "user:manage",
            "audit:read",
        }
    ),
}

EDITOR_ROLES = frozenset({"gis_analyst", "project_manager", "admin", "editor", "verifier"})
MANAGER_ROLES = frozenset({"project_manager", "admin", "verifier"})
PUBLISHER_ROLES = MANAGER_ROLES
ADMIN_ROLES = frozenset({"admin"})

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def normalize_role(role: str) -> str:
    return _LEGACY_ROLE_MAP.get(role, role)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_opaque_token() -> str:
    return secrets.token_urlsafe(32)


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    role: str
    # None means unrestricted (only permitted for superadmin or legacy admin JWT wildcard).
    # Empty frozenset denies all village-part scopes.
    allowed_part_ids: Optional[FrozenSet[str]] = frozenset()
    email: Optional[str] = None
    full_name: Optional[str] = None
    organization_id: Optional[str] = None
    organization_name: Optional[str] = None
    session_id: Optional[str] = None
    auth_method: str = "jwt"  # "session" | "jwt"
    is_superadmin: bool = False
    email_verified: bool = True

    @property
    def canonical_role(self) -> str:
        return normalize_role(self.role)

    @property
    def permissions(self) -> FrozenSet[str]:
        return ROLE_PERMISSIONS.get(self.canonical_role, frozenset())

    def has_permission(self, perm: str) -> bool:
        if self.is_superadmin:
            return True
        return perm in self.permissions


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
    """Signs a compact HS256 JWT for testing, CLI tooling, or internal service auth."""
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
        auth_method="jwt",
        is_superadmin=(role == "admin" and allowed_parts is None),
    )


def _compute_allowed_parts_for_session(
    db: Session,
    *,
    user_id: str,
    organization_id: Optional[str],
    org_role: str,
    is_superadmin: bool,
) -> Optional[FrozenSet[str]]:
    if is_superadmin:
        return None
    if not organization_id:
        return frozenset()

    # Org admins, project_managers, gis_analysts, and viewers within their active org
    # receive access ONLY to imagery_assets belonging to that org (or explicitly shared
    # via project_memberships inside that org). Orphan legacy assets (organization_id IS NULL)
    # are NEVER returned to non-superadmin users.
    rows = db.execute(
        text(
            """
            SELECT DISTINCT id::text
            FROM imagery_assets
            WHERE organization_id = CAST(:org_id AS uuid)
            UNION
            SELECT DISTINCT pm.asset_id::text
            FROM project_memberships pm
            JOIN imagery_assets ia ON ia.id = pm.asset_id
            WHERE pm.user_id = CAST(:uid AS uuid)
              AND pm.organization_id = CAST(:org_id AS uuid)
              AND ia.organization_id = CAST(:org_id AS uuid)
            """
        ),
        {"org_id": organization_id, "uid": user_id},
    ).fetchall()
    return frozenset(r[0] for r in rows)


def _verify_csrf_if_needed(request: Request, csrf_token_hash: str) -> None:
    if request.method.upper() not in _STATE_CHANGING_METHODS:
        return
    settings = get_settings()
    header_token = (request.headers.get("X-CSRF-Token") or "").strip()
    cookie_token = (request.cookies.get(settings.csrf_cookie_name) or "").strip()
    if not header_token or not cookie_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing CSRF protection token.",
        )
    if not hmac.compare_digest(header_token, cookie_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF token mismatch.",
        )
    if not hmac.compare_digest(hash_token(header_token), csrf_token_hash):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid CSRF token for this session.",
        )


def _authenticate_from_cookie(
    request: Request,
    db: Session,
    *,
    enforce_csrf: bool = True,
) -> Optional[AuthenticatedUser]:
    settings = get_settings()
    raw_session = request.cookies.get(settings.session_cookie_name)
    if not raw_session:
        return None

    token_digest = hash_token(raw_session.strip())
    row = db.execute(
        text(
            """
            SELECT
                s.id::text AS session_id,
                s.csrf_token_hash,
                s.expires_at,
                s.revoked_at,
                s.active_organization_id::text,
                u.id::text AS user_id,
                u.email,
                u.full_name,
                u.is_active,
                u.is_superadmin,
                u.email_verified,
                o.name AS org_name,
                o.is_active AS org_active,
                om.role AS org_role
            FROM auth_sessions s
            JOIN users u ON u.id = s.user_id
            LEFT JOIN organizations o ON o.id = s.active_organization_id
            LEFT JOIN organization_memberships om
              ON om.organization_id = s.active_organization_id
             AND om.user_id = u.id
             AND om.is_active = TRUE
            WHERE s.token_hash = :token_hash
            """
        ),
        {"token_hash": token_digest},
    ).fetchone()

    if not row:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session not found. Please sign in again.",
        )

    session_id = row[0]
    csrf_hash = row[1]
    expires_at: datetime = row[2]
    revoked_at: Optional[datetime] = row[3]
    org_id: Optional[str] = row[4]
    user_id: str = row[5]
    email: str = row[6]
    full_name: str = row[7]
    user_active: bool = bool(row[8])
    is_superadmin: bool = bool(row[9])
    email_verified: bool = bool(row[10])
    org_name: Optional[str] = row[11]
    org_active: Optional[bool] = row[12]
    org_role: Optional[str] = row[13]

    now = datetime.now(timezone.utc)
    if revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been revoked. Please sign in again.",
        )
    if expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has expired. Please sign in again.",
        )
    if not user_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This user account has been deactivated.",
        )

    if enforce_csrf:
        _verify_csrf_if_needed(request, csrf_hash)

    # Determine effective role within active organization
    if org_id and (org_active is False) and not is_superadmin:
        effective_role = "viewer"
        effective_org_id = None
    elif org_role:
        effective_role = org_role
        effective_org_id = org_id
    elif is_superadmin:
        effective_role = "admin"
        effective_org_id = org_id
    else:
        effective_role = "viewer"
        effective_org_id = None

    allowed_parts = _compute_allowed_parts_for_session(
        db,
        user_id=user_id,
        organization_id=effective_org_id,
        org_role=effective_role,
        is_superadmin=is_superadmin,
    )

    # Touch last_seen_at asynchronously / lightly without failing read-only transactions
    try:
        db.execute(
            text("UPDATE auth_sessions SET last_seen_at = NOW() WHERE id = CAST(:sid AS uuid)"),
            {"sid": session_id},
        )
        db.commit()
    except Exception:
        db.rollback()

    return AuthenticatedUser(
        user_id=user_id,
        role=effective_role,
        allowed_part_ids=allowed_parts,
        email=email,
        full_name=full_name,
        organization_id=effective_org_id,
        organization_name=org_name if effective_org_id else None,
        session_id=session_id,
        auth_method="session",
        is_superadmin=is_superadmin,
        email_verified=email_verified,
    )


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    """Authenticates via HttpOnly session cookie (primary) or HS256 Bearer JWT (internal/CLI)."""
    cookie_user = _authenticate_from_cookie(request, db, enforce_csrf=True)
    if cookie_user is not None:
        return cookie_user

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        settings = get_settings()
        if not settings.auth_secret_key:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication is not configured on this server (missing AUTH_SECRET_KEY).",
            )
        token = auth_header[7:].strip()
        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Empty Bearer authentication token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return verify_access_token(token, settings.auth_secret_key)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required. Please sign in.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_editor(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    if not (user.is_superadmin or user.role in EDITOR_ROLES):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Edit permission requires role: gis_analyst, project_manager, or admin.",
        )
    return user


def require_uploader(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    if not (user.is_superadmin or user.role in MANAGER_ROLES):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Upload and processing permission requires role: project_manager or admin.",
        )
    return user


def require_publisher(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    if not (user.is_superadmin or user.role in PUBLISHER_ROLES):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Publication permission requires role: project_manager or admin.",
        )
    return user


def require_admin(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    if not (user.is_superadmin or user.canonical_role in ADMIN_ROLES):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrative permission requires role: admin.",
        )
    return user


def ensure_part_access(user: AuthenticatedUser, part_id: str) -> None:
    """Enforces organization/project village-part scope on the server side."""
    if user.is_superadmin or (user.canonical_role == "admin" and user.allowed_part_ids is None):
        return
    if user.allowed_part_ids is not None and part_id in user.allowed_part_ids:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"User is not authorized to access village part '{part_id}'.",
    )


def ensure_asset_uuid_access(user: AuthenticatedUser, asset_id: UUID) -> None:
    ensure_part_access(user, str(asset_id))
