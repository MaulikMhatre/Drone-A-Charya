"""Production authentication service backed by Argon2id and PostgreSQL sessions.

Enforces:
- Argon2id password hashing (via argon2-cffi; zero custom cryptography)
- Password policy validation (length >= 10, uppercase/lowercase/digit/symbol diversity)
- Non-enumerating forgot-password & resend-verification responses
- Single-use SHA-256-hashed email verification and password reset tokens
- Opaque 256-bit server-managed sessions with rotation & revocation
- Progressive failed-login lockout
- Append-only security audit event recording
"""

from datetime import datetime, timedelta, timezone
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import HTTPException, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import (
    ROLE_PERMISSIONS,
    generate_opaque_token,
    hash_token,
    normalize_role,
)
from app.models.auth import (
    AuthSession,
    EmailVerificationToken,
    Organization,
    OrganizationMembership,
    PasswordResetToken,
    SecurityAuditEvent,
    User,
)
from app.services.email_service import send_password_reset_email, send_verification_email

_ph = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=2)
_SLUG_CLEAN = re.compile(r"[^a-z0-9]+")


def hash_password(plain: str) -> str:
    return _ph.hash(plain)


def verify_password(plain: str, password_hash: str) -> Tuple[bool, bool]:
    """Returns (is_valid, needs_rehash)."""
    try:
        ok = _ph.verify(password_hash, plain)
        return ok, _ph.check_needs_rehash(password_hash)
    except (VerifyMismatchError, InvalidHashError, ValueError):
        return False, False


def validate_password_strength(password: str, confirm_password: Optional[str] = None) -> None:
    if confirm_password is not None and password != confirm_password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Passwords do not match.",
        )
    if len(password) < 10:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must be at least 10 characters long.",
        )
    classes = sum(
        [
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        ]
    )
    if classes < 3:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must include at least 3 of: lowercase, uppercase, digit, symbol.",
        )


def slugify_org(name: str) -> str:
    base = _SLUG_CLEAN.sub("-", name.lower()).strip("-")[:48] or "workspace"
    return f"{base}-{secrets.token_hex(3)}"


def log_security_event(
    db: Session,
    *,
    event_type: str,
    severity: str = "info",
    organization_id: Optional[UUID] = None,
    actor_user_id: Optional[UUID] = None,
    actor_email: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    event = SecurityAuditEvent(
        id=uuid4(),
        organization_id=organization_id,
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        event_type=event_type,
        severity=severity,
        target_type=target_type,
        target_id=target_id,
        ip_address=(ip_address or "")[:64] or None,
        user_agent=(user_agent or "")[:512] or None,
        details_json=details or {},
    )
    db.add(event)


def _cookie_secure_flag() -> bool:
    settings = get_settings()
    if settings.session_cookie_secure is not None:
        return bool(settings.session_cookie_secure)
    return settings.app_env.lower() == "production"


def set_session_cookies(
    response: Response,
    *,
    raw_session_token: str,
    raw_csrf_token: str,
    max_age_seconds: int,
) -> None:
    settings = get_settings()
    secure = _cookie_secure_flag()
    samesite = settings.session_cookie_samesite.lower()
    domain = settings.session_cookie_domain or None

    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_session_token,
        max_age=max_age_seconds,
        path="/",
        domain=domain,
        secure=secure,
        httponly=True,
        samesite=samesite,
    )
    response.set_cookie(
        key=settings.csrf_cookie_name,
        value=raw_csrf_token,
        max_age=max_age_seconds,
        path="/",
        domain=domain,
        secure=secure,
        httponly=False,
        samesite=samesite,
    )


def clear_session_cookies(response: Response) -> None:
    settings = get_settings()
    domain = settings.session_cookie_domain or None
    response.delete_cookie(key=settings.session_cookie_name, path="/", domain=domain)
    response.delete_cookie(key=settings.csrf_cookie_name, path="/", domain=domain)


def create_server_session(
    db: Session,
    *,
    user: User,
    active_organization_id: Optional[UUID],
    remember_me: bool,
    ip_address: Optional[str],
    user_agent: Optional[str],
    rotated_from_id: Optional[UUID] = None,
) -> Tuple[AuthSession, str, str, int]:
    settings = get_settings()
    ttl = (
        settings.session_remember_ttl_seconds if remember_me else settings.session_ttl_seconds
    )
    raw_session = generate_opaque_token()
    raw_csrf = generate_opaque_token()
    now = datetime.now(timezone.utc)
    sess = AuthSession(
        id=uuid4(),
        token_hash=hash_token(raw_session),
        csrf_token_hash=hash_token(raw_csrf),
        user_id=user.id,
        active_organization_id=active_organization_id,
        ip_address=(ip_address or "")[:64] or None,
        user_agent=(user_agent or "")[:512] or None,
        remember_me=bool(remember_me),
        expires_at=now + timedelta(seconds=ttl),
        last_seen_at=now,
        rotated_from_id=rotated_from_id,
    )
    db.add(sess)
    return sess, raw_session, raw_csrf, ttl


def issue_email_verification_token(db: Session, user: User) -> str:
    settings = get_settings()
    raw = generate_opaque_token()
    now = datetime.now(timezone.utc)
    rec = EmailVerificationToken(
        id=uuid4(),
        user_id=user.id,
        token_hash=hash_token(raw),
        expires_at=now + timedelta(seconds=settings.email_verification_ttl_seconds),
    )
    db.add(rec)
    return raw


def issue_password_reset_token(db: Session, user: User, ip_address: Optional[str]) -> str:
    settings = get_settings()
    raw = generate_opaque_token()
    now = datetime.now(timezone.utc)
    rec = PasswordResetToken(
        id=uuid4(),
        user_id=user.id,
        token_hash=hash_token(raw),
        expires_at=now + timedelta(seconds=settings.password_reset_ttl_seconds),
        request_ip=(ip_address or "")[:64] or None,
    )
    db.add(rec)
    return raw


def build_user_profile(
    db: Session,
    user: User,
    active_organization_id: Optional[str],
) -> Dict[str, Any]:
    rows = db.execute(
        select(OrganizationMembership, Organization)
        .join(Organization, Organization.id == OrganizationMembership.organization_id)
        .where(OrganizationMembership.user_id == user.id)
        .order_by(Organization.name.asc())
    ).all()

    memberships = [
        {
            "organization_id": str(org.id),
            "organization_name": org.name,
            "organization_slug": org.slug,
            "role": m.role,
            "is_active": bool(m.is_active and org.is_active),
        }
        for m, org in rows
    ]

    chosen_org_id: Optional[str] = None
    chosen_org_name: Optional[str] = None
    chosen_role = "viewer"

    for m in memberships:
        if active_organization_id and m["organization_id"] == active_organization_id and m["is_active"]:
            chosen_org_id = m["organization_id"]
            chosen_org_name = m["organization_name"]
            chosen_role = m["role"]
            break

    if not chosen_org_id:
        first_active = next((m for m in memberships if m["is_active"]), None)
        if first_active:
            chosen_org_id = first_active["organization_id"]
            chosen_org_name = first_active["organization_name"]
            chosen_role = first_active["role"]

    if user.is_superadmin and not chosen_org_id:
        chosen_role = "admin"
    elif user.is_superadmin:
        chosen_role = "admin"

    canonical = normalize_role(chosen_role)
    perms = sorted(ROLE_PERMISSIONS.get(canonical, frozenset()))

    return {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "is_active": bool(user.is_active),
        "is_superadmin": bool(user.is_superadmin),
        "email_verified": bool(user.email_verified),
        "active_organization_id": chosen_org_id,
        "active_organization_name": chosen_org_name,
        "active_role": canonical,
        "permissions": perms,
        "memberships": memberships,
        "last_login_at": user.last_login_at,
        "created_at": user.created_at,
    }


def register_user(
    db: Session,
    *,
    full_name: str,
    email: str,
    password: str,
    confirm_password: str,
    accept_terms: bool,
    ip_address: Optional[str],
    user_agent: Optional[str],
) -> Dict[str, Any]:
    settings = get_settings()
    if not settings.auth_allow_self_registration:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Self-registration is disabled on this workspace.",
        )
    if not accept_terms:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="You must accept the terms of use to create an account.",
        )
    validate_password_strength(password, confirm_password)

    existing = db.scalar(select(User).where(func.lower(User.email) == email.lower()))
    if existing is not None:
        # Generic conflict message without disclosing account metadata
        log_security_event(
            db,
            event_type="auth.register.duplicate",
            severity="warning",
            actor_email=email,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account could not be created with that email address. Try signing in or resetting your password.",
        )

    user = User(
        id=uuid4(),
        email=email.lower(),
        full_name=full_name,
        password_hash=hash_password(password),
        is_active=True,
        is_superadmin=False,
        email_verified=False,
    )
    # Create an isolated personal workspace so newly registered users NEVER see
    # existing pilot data or another organization's imagery/parcels.
    org = Organization(
        id=uuid4(),
        name=f"{full_name}'s Workspace",
        slug=slugify_org(full_name),
        is_active=True,
    )
    membership = OrganizationMembership(
        id=uuid4(),
        organization_id=org.id,
        user_id=user.id,
        role="admin",
        is_active=True,
    )
    db.add(user)
    db.add(org)
    db.flush()
    db.add(membership)
    db.flush()

    raw_token = issue_email_verification_token(db, user)
    log_security_event(
        db,
        event_type="auth.register.success",
        severity="info",
        organization_id=org.id,
        actor_user_id=user.id,
        actor_email=user.email,
        target_type="user",
        target_id=str(user.id),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    db.commit()

    email_sent = send_verification_email(user.email, user.full_name, raw_token)
    result: Dict[str, Any] = {
        "status": "verification_required",
        "message": (
            "Account created. Check your email inbox for a verification link."
            if email_sent
            else "Account created. Email delivery is not configured on this server; contact an administrator to verify your address."
        ),
        "email_sent": email_sent,
    }
    if settings.dev_expose_action_tokens and not email_sent:
        result["dev_token_preview"] = raw_token
    return result


def authenticate_user(
    db: Session,
    *,
    email: str,
    password: str,
    remember_me: bool,
    ip_address: Optional[str],
    user_agent: Optional[str],
) -> Tuple[User, Optional[UUID], AuthSession, str, str, int]:
    settings = get_settings()
    user = db.scalar(select(User).where(func.lower(User.email) == email.lower()))
    now = datetime.now(timezone.utc)

    # Constant-work dummy hash check when user does not exist (reduces timing oracle)
    if user is None:
        verify_password(password, hash_password(secrets.token_urlsafe(16)))
        log_security_event(
            db,
            event_type="auth.login.failed",
            severity="warning",
            actor_email=email,
            ip_address=ip_address,
            user_agent=user_agent,
            details={"reason": "invalid_credentials"},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    if not user.is_active:
        log_security_event(
            db,
            event_type="auth.login.blocked_inactive",
            severity="warning",
            actor_user_id=user.id,
            actor_email=user.email,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been deactivated. Contact your administrator.",
        )

    if user.locked_until and user.locked_until > now:
        log_security_event(
            db,
            event_type="auth.login.blocked_lockout",
            severity="warning",
            actor_user_id=user.id,
            actor_email=user.email,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Account temporarily locked due to repeated failed sign-in attempts. Try again later.",
        )

    ok, needs_rehash = verify_password(password, user.password_hash)
    if not ok:
        user.failed_login_count = int(user.failed_login_count or 0) + 1
        if user.failed_login_count >= settings.auth_max_failed_logins:
            user.locked_until = now + timedelta(seconds=settings.auth_lockout_seconds)
            sev = "critical"
            evt = "auth.login.locked_out"
        else:
            sev = "warning"
            evt = "auth.login.failed"
        log_security_event(
            db,
            event_type=evt,
            severity=sev,
            actor_user_id=user.id,
            actor_email=user.email,
            ip_address=ip_address,
            user_agent=user_agent,
            details={"failed_count": user.failed_login_count},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    if settings.auth_require_email_verification_for_login and not user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Verify your email address before signing in.",
        )

    if needs_rehash:
        user.password_hash = hash_password(password)
    user.failed_login_count = 0
    user.locked_until = None
    user.last_login_at = now

    first_membership = db.scalar(
        select(OrganizationMembership)
        .join(Organization, Organization.id == OrganizationMembership.organization_id)
        .where(
            OrganizationMembership.user_id == user.id,
            OrganizationMembership.is_active == True,  # noqa: E712
            Organization.is_active == True,  # noqa: E712
        )
        .order_by(OrganizationMembership.created_at.asc())
        .limit(1)
    )
    active_org_id = first_membership.organization_id if first_membership else None

    sess, raw_session, raw_csrf, ttl = create_server_session(
        db,
        user=user,
        active_organization_id=active_org_id,
        remember_me=remember_me,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    log_security_event(
        db,
        event_type="auth.login.success",
        severity="info",
        organization_id=active_org_id,
        actor_user_id=user.id,
        actor_email=user.email,
        target_type="session",
        target_id=str(sess.id),
        ip_address=ip_address,
        user_agent=user_agent,
        details={"remember_me": remember_me},
    )
    db.commit()
    return user, active_org_id, sess, raw_session, raw_csrf, ttl


def revoke_session_by_id(
    db: Session,
    *,
    session_id: UUID,
    actor_user_id: UUID,
    actor_email: Optional[str],
    organization_id: Optional[UUID],
    is_admin: bool,
    ip_address: Optional[str],
    user_agent: Optional[str],
) -> None:
    sess = db.get(AuthSession, session_id)
    if not sess:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    if sess.user_id != actor_user_id and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only revoke your own sessions.",
        )
    if sess.revoked_at is None:
        sess.revoked_at = datetime.now(timezone.utc)
        log_security_event(
            db,
            event_type="auth.session.revoked",
            severity="info",
            organization_id=organization_id,
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            target_type="session",
            target_id=str(sess.id),
            ip_address=ip_address,
            user_agent=user_agent,
        )
        db.commit()


def revoke_all_user_sessions(
    db: Session,
    user_id: UUID,
    *,
    exclude_session_id: Optional[UUID] = None,
) -> int:
    q = select(AuthSession).where(
        AuthSession.user_id == user_id,
        AuthSession.revoked_at.is_(None),
    )
    if exclude_session_id is not None:
        q = q.where(AuthSession.id != exclude_session_id)
    sessions = db.scalars(q).all()
    now = datetime.now(timezone.utc)
    for s in sessions:
        s.revoked_at = now
    return len(sessions)


def verify_email_token(
    db: Session,
    *,
    raw_token: str,
    ip_address: Optional[str],
    user_agent: Optional[str],
) -> Dict[str, Any]:
    digest = hash_token(raw_token.strip())
    rec = db.scalar(select(EmailVerificationToken).where(EmailVerificationToken.token_hash == digest))
    now = datetime.now(timezone.utc)
    if not rec or rec.used_at is not None or rec.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This verification link is invalid or has expired. Request a new verification email.",
        )
    user = db.get(User, rec.user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Account not found for this verification link.",
        )
    rec.used_at = now
    user.email_verified = True
    user.email_verified_at = now
    log_security_event(
        db,
        event_type="auth.email.verified",
        severity="info",
        actor_user_id=user.id,
        actor_email=user.email,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    db.commit()
    return {"status": "verified", "message": "Email address verified. You can now sign in."}


def request_password_reset(
    db: Session,
    *,
    email: str,
    ip_address: Optional[str],
    user_agent: Optional[str],
) -> Dict[str, Any]:
    settings = get_settings()
    user = db.scalar(select(User).where(func.lower(User.email) == email.lower()))
    generic_msg = (
        "If an account exists for that email address, we have sent password reset instructions."
    )
    raw_token: Optional[str] = None
    email_sent = False
    if user and user.is_active:
        raw_token = issue_password_reset_token(db, user, ip_address)
        log_security_event(
            db,
            event_type="auth.password_reset.requested",
            severity="info",
            actor_user_id=user.id,
            actor_email=user.email,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        db.commit()
        email_sent = send_password_reset_email(user.email, user.full_name, raw_token)
    else:
        log_security_event(
            db,
            event_type="auth.password_reset.unknown_email",
            severity="info",
            actor_email=email,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        db.commit()

    out: Dict[str, Any] = {"status": "accepted", "message": generic_msg, "email_sent": email_sent}
    if settings.dev_expose_action_tokens and raw_token and not email_sent:
        out["dev_token_preview"] = raw_token
    return out


def consume_password_reset(
    db: Session,
    *,
    raw_token: str,
    new_password: str,
    confirm_password: str,
    ip_address: Optional[str],
    user_agent: Optional[str],
) -> Dict[str, Any]:
    validate_password_strength(new_password, confirm_password)
    digest = hash_token(raw_token.strip())
    rec = db.scalar(select(PasswordResetToken).where(PasswordResetToken.token_hash == digest))
    now = datetime.now(timezone.utc)
    if not rec or rec.used_at is not None or rec.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This password reset link is invalid, already used, or expired.",
        )
    user = db.get(User, rec.user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unable to reset password for this account.",
        )

    rec.used_at = now
    user.password_hash = hash_password(new_password)
    user.failed_login_count = 0
    user.locked_until = None
    revoked = revoke_all_user_sessions(db, user.id)
    log_security_event(
        db,
        event_type="auth.password_reset.completed",
        severity="info",
        actor_user_id=user.id,
        actor_email=user.email,
        ip_address=ip_address,
        user_agent=user_agent,
        details={"revoked_sessions": revoked},
    )
    db.commit()
    return {
        "status": "reset_complete",
        "message": "Password updated. All previous sessions have been signed out.",
    }
