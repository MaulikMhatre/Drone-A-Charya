from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


def _normalize_email(val: str) -> str:
    cleaned = val.strip().lower()
    if "@" not in cleaned or "." not in cleaned.split("@", 1)[-1] or len(cleaned) > 320:
        raise ValueError("Enter a valid email address.")
    return cleaned


class RegisterRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=160)
    email: str = Field(..., min_length=5, max_length=320)
    password: str = Field(..., min_length=10, max_length=128)
    confirm_password: str = Field(..., min_length=10, max_length=128)
    accept_terms: bool = Field(...)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        return _normalize_email(v)

    @field_validator("full_name")
    @classmethod
    def check_name(cls, v: str) -> str:
        s = " ".join(v.strip().split())
        if len(s) < 2:
            raise ValueError("Full name must be at least 2 characters.")
        return s


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    password: str = Field(..., min_length=1, max_length=128)
    remember_me: bool = False

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        return _normalize_email(v)


class ForgotPasswordRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        return _normalize_email(v)


class ResetPasswordRequest(BaseModel):
    token: str = Field(..., min_length=16, max_length=256)
    new_password: str = Field(..., min_length=10, max_length=128)
    confirm_password: str = Field(..., min_length=10, max_length=128)


class VerifyEmailRequest(BaseModel):
    token: str = Field(..., min_length=16, max_length=256)


class ResendVerificationRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        return _normalize_email(v)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=10, max_length=128)
    confirm_password: str = Field(..., min_length=10, max_length=128)


class UpdateProfileRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=160)

    @field_validator("full_name")
    @classmethod
    def check_name(cls, v: str) -> str:
        s = " ".join(v.strip().split())
        if len(s) < 2:
            raise ValueError("Full name must be at least 2 characters.")
        return s


class SwitchOrganizationRequest(BaseModel):
    organization_id: UUID


class MembershipSummary(BaseModel):
    organization_id: str
    organization_name: str
    organization_slug: str
    role: str
    is_active: bool


class UserProfileResponse(BaseModel):
    id: str
    email: str
    full_name: str
    is_active: bool
    is_superadmin: bool
    email_verified: bool
    active_organization_id: Optional[str] = None
    active_organization_name: Optional[str] = None
    active_role: str
    permissions: List[str]
    memberships: List[MembershipSummary]
    last_login_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class AuthActionResponse(BaseModel):
    status: str
    message: str
    email_sent: Optional[bool] = None
    dev_token_preview: Optional[str] = None


class SessionSummaryResponse(BaseModel):
    id: str
    is_current: bool
    active_organization_id: Optional[str] = None
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None
    remember_me: bool
    expires_at: datetime
    last_seen_at: datetime
    created_at: datetime
    revoked_at: Optional[datetime] = None


class SecurityAuditEventResponse(BaseModel):
    id: str
    organization_id: Optional[str] = None
    actor_user_id: Optional[str] = None
    actor_email: Optional[str] = None
    event_type: str
    severity: str
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None
    details_json: Dict[str, Any]
    created_at: datetime


# --- Admin console schemas ---

class AdminOrganizationResponse(BaseModel):
    id: str
    name: str
    slug: str
    is_active: bool
    member_count: int
    asset_count: int
    created_at: datetime


class AdminCreateOrgRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=160)
    slug: str = Field(..., min_length=2, max_length=80, pattern=r"^[a-z0-9][a-z0-9-]*[a-z0-9]$")


class AdminUserItemResponse(BaseModel):
    id: str
    email: str
    full_name: str
    is_active: bool
    is_superadmin: bool
    email_verified: bool
    role: Optional[str] = None
    membership_active: Optional[bool] = None
    active_session_count: int = 0
    last_login_at: Optional[datetime] = None
    created_at: datetime


class AdminUpdateRoleRequest(BaseModel):
    role: str = Field(..., pattern=r"^(admin|project_manager|gis_analyst|viewer)$")


class AdminUpdateStatusRequest(BaseModel):
    is_active: bool


class AdminAddMemberRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    role: str = Field(default="viewer", pattern=r"^(admin|project_manager|gis_analyst|viewer)$")

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        return _normalize_email(v)
