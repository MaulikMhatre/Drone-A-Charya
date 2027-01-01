"""OIDC / Enterprise SSO extensibility interface.

Disabled by default until OIDC_ENABLED=true, OIDC_ISSUER_URL, OIDC_CLIENT_ID,
and OIDC_CLIENT_SECRET are supplied in the server environment. Surfaces honest
configuration status rather than faking Google/Microsoft sign-in buttons.
"""

from typing import Dict

from app.core.config import get_settings


def get_oidc_status() -> Dict[str, object]:
    settings = get_settings()
    configured = bool(
        settings.oidc_enabled
        and settings.oidc_issuer_url
        and settings.oidc_client_id
        and settings.oidc_client_secret
    )
    return {
        "enabled": configured,
        "provider_name": settings.oidc_provider_name if configured else None,
        "message": (
            f"OIDC provider '{settings.oidc_provider_name}' configured."
            if configured
            else "Enterprise SSO / OIDC is not configured on this environment."
        ),
    }
