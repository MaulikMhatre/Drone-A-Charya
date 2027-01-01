"""Production authentication, RBAC, multi-tenancy, and security audit tables.

Revision ID: 20261223_0011
Revises: 20261223_0010
Create Date: 2026-12-30

Strictly additive migration:
- Creates organizations, users, organization_memberships, project_memberships,
  auth_sessions, email_verification_tokens, password_reset_tokens, and
  security_audit_events.
- Adds nullable organization_id and created_by_user_id foreign keys to
  imagery_assets WITHOUT reassigning any existing pilot data.
- Enforces role CHECK constraints matching ('admin','project_manager','gis_analyst','viewer').
"""
from typing import Sequence, Union

from alembic import op

revision: str = "20261223_0011"
down_revision: Union[str, None] = "20261223_0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS organizations (
            id UUID PRIMARY KEY,
            name VARCHAR(200) NOT NULL,
            slug VARCHAR(120) NOT NULL UNIQUE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            settings_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_organizations_slug ON organizations (slug);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id UUID PRIMARY KEY,
            email VARCHAR(320) NOT NULL UNIQUE,
            full_name VARCHAR(200) NOT NULL,
            password_hash TEXT NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            is_superadmin BOOLEAN NOT NULL DEFAULT FALSE,
            email_verified BOOLEAN NOT NULL DEFAULT FALSE,
            email_verified_at TIMESTAMPTZ NULL,
            failed_login_count INTEGER NOT NULL DEFAULT 0,
            locked_until TIMESTAMPTZ NULL,
            last_login_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users (LOWER(email));
        CREATE INDEX IF NOT EXISTS idx_users_is_active ON users (is_active);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS organization_memberships (
            id UUID PRIMARY KEY,
            organization_id UUID NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            role VARCHAR(32) NOT NULL DEFAULT 'viewer'
                CHECK (role IN ('admin', 'project_manager', 'gis_analyst', 'viewer')),
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_org_membership_org_user UNIQUE (organization_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_org_memberships_org ON organization_memberships (organization_id);
        CREATE INDEX IF NOT EXISTS idx_org_memberships_user ON organization_memberships (user_id);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS project_memberships (
            id UUID PRIMARY KEY,
            organization_id UUID NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
            asset_id UUID NOT NULL REFERENCES imagery_assets(id) ON DELETE CASCADE,
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            role VARCHAR(32) NOT NULL DEFAULT 'viewer'
                CHECK (role IN ('admin', 'project_manager', 'gis_analyst', 'viewer')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_project_membership_asset_user UNIQUE (asset_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_proj_memberships_org ON project_memberships (organization_id);
        CREATE INDEX IF NOT EXISTS idx_proj_memberships_asset ON project_memberships (asset_id);
        CREATE INDEX IF NOT EXISTS idx_proj_memberships_user ON project_memberships (user_id);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS auth_sessions (
            id UUID PRIMARY KEY,
            token_hash CHAR(64) NOT NULL UNIQUE,
            csrf_token_hash CHAR(64) NOT NULL,
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            active_organization_id UUID NULL REFERENCES organizations(id) ON DELETE SET NULL,
            ip_address VARCHAR(64) NULL,
            user_agent VARCHAR(512) NULL,
            remember_me BOOLEAN NOT NULL DEFAULT FALSE,
            expires_at TIMESTAMPTZ NOT NULL,
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            revoked_at TIMESTAMPTZ NULL,
            rotated_from_id UUID NULL REFERENCES auth_sessions(id) ON DELETE SET NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_token_hash ON auth_sessions (token_hash);
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions (user_id);
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires ON auth_sessions (expires_at);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS email_verification_tokens (
            id UUID PRIMARY KEY,
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash CHAR(64) NOT NULL UNIQUE,
            expires_at TIMESTAMPTZ NOT NULL,
            used_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_email_ver_tokens_user ON email_verification_tokens (user_id);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS password_reset_tokens (
            id UUID PRIMARY KEY,
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash CHAR(64) NOT NULL UNIQUE,
            expires_at TIMESTAMPTZ NOT NULL,
            used_at TIMESTAMPTZ NULL,
            request_ip VARCHAR(64) NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_pw_reset_tokens_user ON password_reset_tokens (user_id);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS security_audit_events (
            id UUID PRIMARY KEY,
            organization_id UUID NULL REFERENCES organizations(id) ON DELETE SET NULL,
            actor_user_id UUID NULL REFERENCES users(id) ON DELETE SET NULL,
            actor_email VARCHAR(320) NULL,
            event_type VARCHAR(96) NOT NULL,
            severity VARCHAR(16) NOT NULL DEFAULT 'info'
                CHECK (severity IN ('info', 'warning', 'critical')),
            target_type VARCHAR(64) NULL,
            target_id VARCHAR(128) NULL,
            ip_address VARCHAR(64) NULL,
            user_agent VARCHAR(512) NULL,
            details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_sec_audit_org_created
            ON security_audit_events (organization_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_sec_audit_actor_created
            ON security_audit_events (actor_user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_sec_audit_event_type
            ON security_audit_events (event_type);
        CREATE INDEX IF NOT EXISTS idx_sec_audit_created
            ON security_audit_events (created_at DESC);
        """
    )

    op.execute(
        """
        ALTER TABLE imagery_assets
            ADD COLUMN IF NOT EXISTS organization_id UUID NULL
                REFERENCES organizations(id) ON DELETE SET NULL,
            ADD COLUMN IF NOT EXISTS created_by_user_id UUID NULL
                REFERENCES users(id) ON DELETE SET NULL;
        CREATE INDEX IF NOT EXISTS idx_imagery_assets_org_id
            ON imagery_assets (organization_id);
        CREATE INDEX IF NOT EXISTS idx_imagery_assets_created_by_user_id
            ON imagery_assets (created_by_user_id);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS idx_imagery_assets_created_by_user_id;
        DROP INDEX IF EXISTS idx_imagery_assets_org_id;
        ALTER TABLE imagery_assets
            DROP COLUMN IF EXISTS created_by_user_id,
            DROP COLUMN IF EXISTS organization_id;
        """
    )
    op.execute("DROP TABLE IF EXISTS security_audit_events;")
    op.execute("DROP TABLE IF EXISTS password_reset_tokens;")
    op.execute("DROP TABLE IF EXISTS email_verification_tokens;")
    op.execute("DROP TABLE IF EXISTS auth_sessions;")
    op.execute("DROP TABLE IF EXISTS project_memberships;")
    op.execute("DROP TABLE IF EXISTS organization_memberships;")
    op.execute("DROP TABLE IF EXISTS users;")
    op.execute("DROP TABLE IF EXISTS organizations;")
