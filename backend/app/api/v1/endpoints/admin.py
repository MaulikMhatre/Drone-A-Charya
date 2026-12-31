"""Backend-authorized Admin Console endpoints for users, orgs, roles, sessions, and audit."""

from datetime import datetime, timezone
from typing import List, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.rate_limit import client_ip
from app.core.security import AuthenticatedUser, require_admin
from app.db.session import get_db
from app.models.auth import (
    AuthSession,
    Organization,
    OrganizationMembership,
    SecurityAuditEvent,
    User,
)
from app.models.imagery_asset import ImageryAsset
from app.schemas.auth import (
    AdminAddMemberRequest,
    AdminCreateOrgRequest,
    AdminOrganizationResponse,
    AdminUpdateRoleRequest,
    AdminUpdateStatusRequest,
    AdminUserItemResponse,
    AuthActionResponse,
    SecurityAuditEventResponse,
)
from app.services.auth_service import log_security_event, revoke_all_user_sessions

router = APIRouter(prefix="/admin", tags=["admin"])


def _actor_uuid(user: AuthenticatedUser) -> Optional[UUID]:
    try:
        return UUID(user.user_id)
    except ValueError:
        return None


def _require_org_scope(user: AuthenticatedUser, org_id: Optional[UUID] = None) -> UUID:
    if org_id is not None:
        if user.is_superadmin or (user.organization_id and UUID(user.organization_id) == org_id):
            return org_id
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to manage that organization.",
        )
    if user.organization_id:
        return UUID(user.organization_id)
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Select an active organization first.",
    )


@router.get("/organizations", response_model=List[AdminOrganizationResponse])
def list_organizations(
    user: AuthenticatedUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> List[AdminOrganizationResponse]:
    q = select(Organization).order_by(Organization.created_at.asc())
    if not user.is_superadmin:
        if not user.organization_id:
            return []
        q = q.where(Organization.id == UUID(user.organization_id))
    orgs = db.scalars(q).all()

    out: List[AdminOrganizationResponse] = []
    for org in orgs:
        member_cnt = db.scalar(
            select(func.count(OrganizationMembership.id)).where(
                OrganizationMembership.organization_id == org.id
            )
        ) or 0
        asset_cnt = db.scalar(
            select(func.count(ImageryAsset.id)).where(ImageryAsset.organization_id == org.id)
        ) or 0
        out.append(
            AdminOrganizationResponse(
                id=str(org.id),
                name=org.name,
                slug=org.slug,
                is_active=bool(org.is_active),
                member_count=int(member_cnt),
                asset_count=int(asset_cnt),
                created_at=org.created_at,
            )
        )
    return out


@router.post("/organizations", response_model=AdminOrganizationResponse, status_code=status.HTTP_201_CREATED)
def create_organization(
    payload: AdminCreateOrgRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AdminOrganizationResponse:
    if not user.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only platform super-administrators can create new organizations.",
        )
    existing = db.scalar(select(Organization).where(Organization.slug == payload.slug))
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Organization slug '{payload.slug}' is already in use.",
        )
    org = Organization(id=uuid4(), name=payload.name.strip(), slug=payload.slug, is_active=True)
    db.add(org)
    actor_id = _actor_uuid(user)
    if actor_id:
        db.add(
            OrganizationMembership(
                id=uuid4(), organization_id=org.id, user_id=actor_id, role="admin", is_active=True
            )
        )
    log_security_event(
        db,
        event_type="admin.org.created",
        severity="info",
        organization_id=org.id,
        actor_user_id=actor_id,
        actor_email=user.email,
        target_type="organization",
        target_id=str(org.id),
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        details={"slug": org.slug, "name": org.name},
    )
    db.commit()
    db.refresh(org)
    return AdminOrganizationResponse(
        id=str(org.id),
        name=org.name,
        slug=org.slug,
        is_active=True,
        member_count=1 if actor_id else 0,
        asset_count=0,
        created_at=org.created_at,
    )


@router.get("/users", response_model=List[AdminUserItemResponse])
def list_users(
    organization_id: Optional[UUID] = Query(default=None),
    user: AuthenticatedUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> List[AdminUserItemResponse]:
    now = datetime.now(timezone.utc)
    if user.is_superadmin and organization_id is None:
        users = db.scalars(select(User).order_by(User.created_at.desc()).limit(200)).all()
        out: List[AdminUserItemResponse] = []
        for u in users:
            sess_cnt = db.scalar(
                select(func.count(AuthSession.id)).where(
                    AuthSession.user_id == u.id,
                    AuthSession.revoked_at.is_(None),
                    AuthSession.expires_at > now,
                )
            ) or 0
            # Show membership in admin's active org if present
            role_val = None
            mem_active = None
            if user.organization_id:
                m = db.scalar(
                    select(OrganizationMembership).where(
                        OrganizationMembership.organization_id == UUID(user.organization_id),
                        OrganizationMembership.user_id == u.id,
                    )
                )
                if m:
                    role_val = m.role
                    mem_active = bool(m.is_active)
            out.append(
                AdminUserItemResponse(
                    id=str(u.id),
                    email=u.email,
                    full_name=u.full_name,
                    is_active=bool(u.is_active),
                    is_superadmin=bool(u.is_superadmin),
                    email_verified=bool(u.email_verified),
                    role=role_val or ("admin" if u.is_superadmin else None),
                    membership_active=mem_active,
                    active_session_count=int(sess_cnt),
                    last_login_at=u.last_login_at,
                    created_at=u.created_at,
                )
            )
        return out

    org_id = _require_org_scope(user, organization_id)
    rows = db.execute(
        select(User, OrganizationMembership)
        .join(OrganizationMembership, OrganizationMembership.user_id == User.id)
        .where(OrganizationMembership.organization_id == org_id)
        .order_by(User.full_name.asc())
    ).all()
    out = []
    for u, m in rows:
        sess_cnt = db.scalar(
            select(func.count(AuthSession.id)).where(
                AuthSession.user_id == u.id,
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > now,
            )
        ) or 0
        out.append(
            AdminUserItemResponse(
                id=str(u.id),
                email=u.email,
                full_name=u.full_name,
                is_active=bool(u.is_active),
                is_superadmin=bool(u.is_superadmin),
                email_verified=bool(u.email_verified),
                role=m.role,
                membership_active=bool(m.is_active),
                active_session_count=int(sess_cnt),
                last_login_at=u.last_login_at,
                created_at=u.created_at,
            )
        )
    return out


@router.post("/organizations/{org_id}/members", response_model=AuthActionResponse)
def add_org_member(
    org_id: UUID,
    payload: AdminAddMemberRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    scoped_org = _require_org_scope(user, org_id)
    target = db.scalar(select(User).where(func.lower(User.email) == payload.email.lower()))
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No registered user found with that email address.",
        )

    membership = db.scalar(
        select(OrganizationMembership).where(
            OrganizationMembership.organization_id == scoped_org,
            OrganizationMembership.user_id == target.id,
        )
    )
    if membership:
        membership.role = payload.role
        membership.is_active = True
    else:
        db.add(
            OrganizationMembership(
                id=uuid4(),
                organization_id=scoped_org,
                user_id=target.id,
                role=payload.role,
                is_active=True,
            )
        )

    log_security_event(
        db,
        event_type="admin.member.upserted",
        severity="info",
        organization_id=scoped_org,
        actor_user_id=_actor_uuid(user),
        actor_email=user.email,
        target_type="user",
        target_id=str(target.id),
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        details={"email": target.email, "role": payload.role},
    )
    db.commit()
    return AuthActionResponse(
        status="updated",
        message=f"Assigned {target.email} as {payload.role}.",
    )


@router.patch("/organizations/{org_id}/members/{target_user_id}/role", response_model=AuthActionResponse)
def update_member_role(
    org_id: UUID,
    target_user_id: UUID,
    payload: AdminUpdateRoleRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    scoped_org = _require_org_scope(user, org_id)
    membership = db.scalar(
        select(OrganizationMembership).where(
            OrganizationMembership.organization_id == scoped_org,
            OrganizationMembership.user_id == target_user_id,
        )
    )
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Membership not found in this organization.",
        )

    # Prevent accidental lockout of the last org admin
    if membership.role == "admin" and payload.role != "admin":
        admin_cnt = db.scalar(
            select(func.count(OrganizationMembership.id)).where(
                OrganizationMembership.organization_id == scoped_org,
                OrganizationMembership.role == "admin",
                OrganizationMembership.is_active == True,  # noqa: E712
            )
        ) or 0
        if admin_cnt <= 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot demote the last active administrator of an organization.",
            )

    prev_role = membership.role
    membership.role = payload.role
    log_security_event(
        db,
        event_type="admin.role.changed",
        severity="warning",
        organization_id=scoped_org,
        actor_user_id=_actor_uuid(user),
        actor_email=user.email,
        target_type="user",
        target_id=str(target_user_id),
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        details={"previous_role": prev_role, "new_role": payload.role},
    )
    db.commit()
    return AuthActionResponse(status="updated", message=f"Role updated to {payload.role}.")


@router.patch("/users/{target_user_id}/status", response_model=AuthActionResponse)
def update_user_status(
    target_user_id: UUID,
    payload: AdminUpdateStatusRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    target = db.get(User, target_user_id)
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    if not user.is_superadmin:
        # Org admins may only act on users inside their own active org
        scoped_org = _require_org_scope(user)
        mem = db.scalar(
            select(OrganizationMembership).where(
                OrganizationMembership.organization_id == scoped_org,
                OrganizationMembership.user_id == target_user_id,
            )
        )
        if not mem:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to modify users outside your organization.",
            )
        if target.is_superadmin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only a super-administrator can modify another super-administrator.",
            )

    if str(target.id) == user.user_id and not payload.is_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You cannot deactivate your own account while signed in.",
        )

    target.is_active = bool(payload.is_active)
    revoked = 0
    if not target.is_active:
        revoked = revoke_all_user_sessions(db, target.id)

    log_security_event(
        db,
        event_type="admin.user.status_changed",
        severity="warning" if not payload.is_active else "info",
        organization_id=UUID(user.organization_id) if user.organization_id else None,
        actor_user_id=_actor_uuid(user),
        actor_email=user.email,
        target_type="user",
        target_id=str(target.id),
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        details={"is_active": target.is_active, "revoked_sessions": revoked},
    )
    db.commit()
    return AuthActionResponse(
        status="updated",
        message=(
            "Account activated."
            if payload.is_active
            else f"Account deactivated and {revoked} active session(s) revoked."
        ),
    )


@router.post("/users/{target_user_id}/revoke-sessions", response_model=AuthActionResponse)
def revoke_user_sessions(
    target_user_id: UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AuthActionResponse:
    target = db.get(User, target_user_id)
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    if not user.is_superadmin:
        scoped_org = _require_org_scope(user)
        mem = db.scalar(
            select(OrganizationMembership).where(
                OrganizationMembership.organization_id == scoped_org,
                OrganizationMembership.user_id == target_user_id,
            )
        )
        if not mem:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to revoke sessions outside your organization.",
            )

    revoked = revoke_all_user_sessions(db, target.id)
    log_security_event(
        db,
        event_type="admin.sessions.revoked",
        severity="warning",
        organization_id=UUID(user.organization_id) if user.organization_id else None,
        actor_user_id=_actor_uuid(user),
        actor_email=user.email,
        target_type="user",
        target_id=str(target.id),
        ip_address=client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        details={"revoked_sessions": revoked},
    )
    db.commit()
    return AuthActionResponse(status="revoked", message=f"Revoked {revoked} active session(s).")


@router.get("/security-events", response_model=List[SecurityAuditEventResponse])
def list_security_events(
    limit: int = Query(default=100, ge=1, le=500),
    event_type: Optional[str] = Query(default=None, max_length=96),
    user: AuthenticatedUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> List[SecurityAuditEventResponse]:
    q = select(SecurityAuditEvent).order_by(SecurityAuditEvent.created_at.desc()).limit(limit)
    if not user.is_superadmin:
        if not user.organization_id:
            return []
        q = q.where(SecurityAuditEvent.organization_id == UUID(user.organization_id))
    if event_type:
        q = q.where(SecurityAuditEvent.event_type == event_type)
    rows = db.scalars(q).all()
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
