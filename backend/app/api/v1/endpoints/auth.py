"""Authentication, session management, email verification, and password recovery APIs."""

from datetime import datetime, timezone
from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.rate_limit import client_ip, enforce_rate_limit
from app.core.security import AuthenticatedUser, get_current_user
from app.db.session import get_db
from app.models.auth import (
    AuthSession,
    Organization,
    OrganizationMembership,
    SecurityAuditEvent,
    User,
)
from app.schemas.auth import (
    AuthActionResponse,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    RegisterRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    SecurityAuditEventResponse,
    SessionSummaryResponse,
    SwitchOrganizationRequest,
    UpdateProfileRequest,
    UserProfileResponse,
    VerifyEmailRequest,
)
from app.services.auth_service import (
    authenticate_user,
    build_user_profile,
    clear_session_cookies,
    consume_password_reset,
    create_server_session,
    hash_password,
    issue_email_verification_token,
    log_security_event,
    register_user,
    request_password_reset,
    revoke_all_user_sessions,
    revoke_session_by_id,
    set_session_cookies,
    validate_password_strength,
    verify_email_token,
    verify_password,
)
from app.services.email_service import send_verification_email
from app.services.oidc_service import get_oidc_status

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/providers")
def auth_providers():
    """Returns supported authentication methods (honest OIDC/SSO status)."""
    settings = get_settings()
    return {
        "email_password": True,
        "self_registration": settings.auth_allow_self_registration,
        "email_verification_required": settings.auth_require_email_verification_for_login,
        "oidc": get_oidc_status(),
    }


@router.post("/register", response_model=AuthActionResponse, status_code=status.HTTP_201_CREATED)
def register(
    payload: RegisterRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    settings = get_settings()
    ip = client_ip(request)
    enforce_rate_limit(bucket="register", identifier=ip, limit=settings.rate_limit_register_per_minute)
    result = register_user(
        db,
        full_name=payload.full_name,
        email=payload.email,
        password=payload.password,
        confirm_password=payload.confirm_password,
        accept_terms=payload.accept_terms,
        ip_address=ip,
        user_agent=request.headers.get("User-Agent"),
    )
    return AuthActionResponse(**result)


@router.post("/login", response_model=UserProfileResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> UserProfileResponse:
    settings = get_settings()
    ip = client_ip(request)
    enforce_rate_limit(bucket="login_ip", identifier=ip, limit=settings.rate_limit_login_per_minute)
    enforce_rate_limit(
        bucket="login_acct",
        identifier=f"{ip}:{payload.email}",
        limit=max(6, settings.rate_limit_login_per_minute // 2),
    )

    user, active_org_id, _sess, raw_session, raw_csrf, ttl = authenticate_user(
        db,
        email=payload.email,
        password=payload.password,
        remember_me=payload.remember_me,
        ip_address=ip,
        user_agent=request.headers.get("User-Agent"),
    )
    set_session_cookies(
        response,
        raw_session_token=raw_session,
        raw_csrf_token=raw_csrf,
        max_age_seconds=ttl,
    )
    return UserProfileResponse(
        **build_user_profile(db, user, str(active_org_id) if active_org_id else None)
    )


@router.post("/logout", response_model=AuthActionResponse)
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    settings = get_settings()
    raw_session = request.cookies.get(settings.session_cookie_name)
    if raw_session:
        from app.core.security import hash_token

        sess = db.scalar(
            select(AuthSession).where(AuthSession.token_hash == hash_token(raw_session.strip()))
        )
        if sess and sess.revoked_at is None:
            sess.revoked_at = datetime.now(timezone.utc)
            log_security_event(
                db,
                event_type="auth.logout",
                severity="info",
                organization_id=sess.active_organization_id,
                actor_user_id=sess.user_id,
                target_type="session",
                target_id=str(sess.id),
                ip_address=client_ip(request),
                user_agent=request.headers.get("User-Agent"),
            )
            db.commit()

    clear_session_cookies(response)
    return AuthActionResponse(status="signed_out", message="Signed out successfully.")


@router.get("/me", response_model=UserProfileResponse)
def get_me(
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserProfileResponse:
    if user.auth_method != "session":
        # Synthesize minimal profile for internal CLI/JWT callers without leaking DB accounts
        return UserProfileResponse(
            id=user.user_id,
            email=user.email or f"{user.user_id}@service.local",
            full_name=user.full_name or user.user_id,
            is_active=True,
            is_superadmin=user.is_superadmin,
            email_verified=True,
            active_organization_id=user.organization_id,
            active_organization_name=user.organization_name,
            active_role=user.canonical_role,
            permissions=sorted(user.permissions),
            memberships=[],
        )

    db_user = db.get(User, UUID(user.user_id))
    if not db_user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found.")
    return UserProfileResponse(**build_user_profile(db, db_user, user.organization_id))


@router.patch("/me", response_model=UserProfileResponse)
def update_me(
    payload: UpdateProfileRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserProfileResponse:
    if user.auth_method != "session":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Profile edits require an interactive user session.",
        )
    db_user = db.get(User, UUID(user.user_id))
    if not db_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    db_user.full_name = payload.full_name
    log_security_event(
        db,
        event_type="auth.profile.updated",
        severity="info",
        organization_id=UUID(user.organization_id) if user.organization_id else None,
        actor_user_id=db_user.id,
        actor_email=db_user.email,
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    db.commit()
    db.refresh(db_user)
    return UserProfileResponse(**build_user_profile(db, db_user, user.organization_id))


@router.post("/switch-organization", response_model=UserProfileResponse)
def switch_organization(
    payload: SwitchOrganizationRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserProfileResponse:
    if user.auth_method != "session" or not user.session_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization switching requires an interactive session.",
        )

    db_user = db.get(User, UUID(user.user_id))
    if not db_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    org = db.get(Organization, payload.organization_id)
    if not org or not org.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found.")

    membership = db.scalar(
        select(OrganizationMembership).where(
            OrganizationMembership.organization_id == org.id,
            OrganizationMembership.user_id == db_user.id,
            OrganizationMembership.is_active == True,  # noqa: E712
        )
    )
    if not membership and not db_user.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not an active member of that organization.",
        )

    old_sess = db.get(AuthSession, UUID(user.session_id))
    remember_me = bool(old_sess.remember_me) if old_sess else False
    if old_sess and old_sess.revoked_at is None:
        old_sess.revoked_at = datetime.now(timezone.utc)

    # Rotate session on context switch
    _new_sess, raw_session, raw_csrf, ttl = create_server_session(
        db,
        user=db_user,
        active_organization_id=org.id,
        remember_me=remember_me,
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        rotated_from_id=old_sess.id if old_sess else None,
    )
    log_security_event(
        db,
        event_type="auth.org.switched",
        severity="info",
        organization_id=org.id,
        actor_user_id=db_user.id,
        actor_email=db_user.email,
        target_type="organization",
        target_id=str(org.id),
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    db.commit()

    set_session_cookies(
        response,
        raw_session_token=raw_session,
        raw_csrf_token=raw_csrf,
        max_age_seconds=ttl,
    )
    return UserProfileResponse(**build_user_profile(db, db_user, str(org.id)))


@router.post("/verify-email", response_model=AuthActionResponse)
def verify_email(
    payload: VerifyEmailRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    ip = client_ip(request)
    enforce_rate_limit(bucket="verify_email", identifier=ip, limit=15)
    result = verify_email_token(
        db,
        raw_token=payload.token,
        ip_address=ip,
        user_agent=request.headers.get("User-Agent"),
    )
    return AuthActionResponse(**result)


@router.post("/resend-verification", response_model=AuthActionResponse)
def resend_verification(
    payload: ResendVerificationRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    settings = get_settings()
    ip = client_ip(request)
    enforce_rate_limit(bucket="resend_verify", identifier=ip, limit=settings.rate_limit_reset_per_minute)
    user = db.scalar(select(User).where(func.lower(User.email) == payload.email.lower()))
    generic_msg = (
        "If an unverified account exists for that email address, a new verification link has been sent."
    )
    email_sent = False
    raw_token = None
    if user and user.is_active and not user.email_verified:
        raw_token = issue_email_verification_token(db, user)
        log_security_event(
            db,
            event_type="auth.email.verification_resent",
            severity="info",
            actor_user_id=user.id,
            actor_email=user.email,
            ip_address=ip,
            user_agent=request.headers.get("User-Agent"),
        )
        db.commit()
        email_sent = send_verification_email(user.email, user.full_name, raw_token)
    out = AuthActionResponse(status="accepted", message=generic_msg, email_sent=email_sent)
    if settings.dev_expose_action_tokens and raw_token and not email_sent:
        out.dev_token_preview = raw_token
    return out


@router.post("/forgot-password", response_model=AuthActionResponse)
def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    settings = get_settings()
    ip = client_ip(request)
    enforce_rate_limit(bucket="forgot_pw", identifier=ip, limit=settings.rate_limit_reset_per_minute)
    result = request_password_reset(
        db,
        email=payload.email,
        ip_address=ip,
        user_agent=request.headers.get("User-Agent"),
    )
    return AuthActionResponse(**result)


@router.post("/reset-password", response_model=AuthActionResponse)
def reset_password(
    payload: ResetPasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    settings = get_settings()
    ip = client_ip(request)
    enforce_rate_limit(bucket="reset_pw", identifier=ip, limit=settings.rate_limit_reset_per_minute)
    result = consume_password_reset(
        db,
        raw_token=payload.token,
        new_password=payload.new_password,
        confirm_password=payload.confirm_password,
        ip_address=ip,
        user_agent=request.headers.get("User-Agent"),
    )
    return AuthActionResponse(**result)


@router.post("/change-password", response_model=AuthActionResponse)
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    if user.auth_method != "session" or not user.session_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password changes require an interactive session.",
        )
    enforce_rate_limit(bucket="change_pw", identifier=user.user_id, limit=10)
    validate_password_strength(payload.new_password, payload.confirm_password)

    db_user = db.get(User, UUID(user.user_id))
    if not db_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    ok, _ = verify_password(payload.current_password, db_user.password_hash)
    if not ok:
        log_security_event(
            db,
            event_type="auth.password_change.failed",
            severity="warning",
            actor_user_id=db_user.id,
            actor_email=db_user.email,
            ip_address=client_ip(request),
            user_agent=request.headers.get("User-Agent"),
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password is incorrect.",
        )

    db_user.password_hash = hash_password(payload.new_password)
    old_sid = UUID(user.session_id)
    old_sess = db.get(AuthSession, old_sid)
    remember_me = bool(old_sess.remember_me) if old_sess else False
    revoked_count = revoke_all_user_sessions(db, db_user.id)

    _new_sess, raw_session, raw_csrf, ttl = create_server_session(
        db,
        user=db_user,
        active_organization_id=UUID(user.organization_id) if user.organization_id else None,
        remember_me=remember_me,
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        rotated_from_id=old_sid,
    )
    log_security_event(
        db,
        event_type="auth.password_change.success",
        severity="info",
        organization_id=UUID(user.organization_id) if user.organization_id else None,
        actor_user_id=db_user.id,
        actor_email=db_user.email,
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        details={"revoked_sessions": revoked_count},
    )
    db.commit()
    set_session_cookies(
        response,
        raw_session_token=raw_session,
        raw_csrf_token=raw_csrf,
        max_age_seconds=ttl,
    )
    return AuthActionResponse(
        status="password_updated",
        message="Password updated and other active sessions signed out.",
    )


@router.get("/sessions", response_model=List[SessionSummaryResponse])
def list_my_sessions(
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[SessionSummaryResponse]:
    if user.auth_method != "session":
        return []
    now = datetime.now(timezone.utc)
    rows = db.scalars(
        select(AuthSession)
        .where(
            AuthSession.user_id == UUID(user.user_id),
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > now,
        )
        .order_by(AuthSession.last_seen_at.desc())
    ).all()
    return [
        SessionSummaryResponse(
            id=str(s.id),
            is_current=(str(s.id) == user.session_id),
            active_organization_id=str(s.active_organization_id) if s.active_organization_id else None,
            ip_address=s.ip_address,
            user_agent=s.user_agent,
            remember_me=bool(s.remember_me),
            expires_at=s.expires_at,
            last_seen_at=s.last_seen_at,
            created_at=s.created_at,
            revoked_at=s.revoked_at,
        )
        for s in rows
    ]


@router.delete("/sessions/{session_id}", response_model=AuthActionResponse)
def revoke_my_session(
    session_id: UUID,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    if user.auth_method != "session":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Requires interactive session.")
    revoke_session_by_id(
        db,
        session_id=session_id,
        actor_user_id=UUID(user.user_id),
        actor_email=user.email,
        organization_id=UUID(user.organization_id) if user.organization_id else None,
        is_admin=False,
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    if str(session_id) == user.session_id:
        clear_session_cookies(response)
    return AuthActionResponse(status="revoked", message="Session revoked.")


@router.get("/security-events", response_model=List[SecurityAuditEventResponse])
def list_my_security_events(
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[SecurityAuditEventResponse]:
    if user.auth_method != "session":
        return []
    rows = db.scalars(
        select(SecurityAuditEvent)
        .where(SecurityAuditEvent.actor_user_id == UUID(user.user_id))
        .order_by(SecurityAuditEvent.created_at.desc())
        .limit(50)
    ).all()
    return [
        SecurityAuditEventResponse(
            id=str(e.id),
            organization_id=str(e.organization_id) if e.organization_id else None,
            actor_user_id=str(e.actor_user_id) if e.actor_user_id else None,
            actor_email=e.actor_email,
            event_type=e.event_type,
            severity=e.severity,
            target_type=e.target_type,
            target_id=e.target_id,
            ip_address=e.ip_address,
            user_agent=e.user_agent,
            details_json=e.details_json or {},
            created_at=e.created_at,
        )
        for e in rows
    ]
