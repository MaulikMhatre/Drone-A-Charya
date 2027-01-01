"""Email delivery adapter for verification and password-reset workflows.

Supports real SMTP when SMTP_HOST is configured. In local development without
SMTP, never logs plaintext passwords and only exposes one-time action tokens
in API responses when DEV_EXPOSE_ACTION_TOKENS=True is explicitly enabled.
"""

from email.message import EmailMessage
import logging
import smtplib
import ssl

from app.core.config import get_settings

logger = logging.getLogger(__name__)


def _send_smtp(to_email: str, subject: str, body: str) -> bool:
    settings = get_settings()
    if not settings.smtp_host:
        return False

    msg = EmailMessage()
    msg["From"] = settings.smtp_from_email
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
            if settings.smtp_use_tls:
                context = ssl.create_default_context()
                smtp.starttls(context=context)
            if settings.smtp_username and settings.smtp_password:
                smtp.login(settings.smtp_username, settings.smtp_password)
            smtp.send_message(msg)
        return True
    except Exception:
        logger.exception("Failed to send SMTP email", extra={"recipient": to_email})
        return False


def send_verification_email(to_email: str, full_name: str, token: str) -> bool:
    settings = get_settings()
    verify_url = f"{settings.public_app_url.rstrip('/')}/verify-email?token={token}"
    body = (
        f"Hello {full_name},\n\n"
        "Verify your email address for Drone-A-Charya by opening the link below:\n\n"
        f"{verify_url}\n\n"
        "This link expires in 24 hours. If you did not create an account, ignore this email."
    )
    sent = _send_smtp(to_email, "Verify your Drone-A-Charya email", body)
    if not sent:
        logger.info("SMTP not configured; email verification message skipped for %s", to_email)
    return sent


def send_password_reset_email(to_email: str, full_name: str, token: str) -> bool:
    settings = get_settings()
    reset_url = f"{settings.public_app_url.rstrip('/')}/reset-password?token={token}"
    body = (
        f"Hello {full_name},\n\n"
        "A password reset was requested for your Drone-A-Charya account.\n"
        "Open the link below to choose a new password (valid for 1 hour, single use):\n\n"
        f"{reset_url}\n\n"
        "If you did not request a password reset, you can safely ignore this message."
    )
    sent = _send_smtp(to_email, "Reset your Drone-A-Charya password", body)
    if not sent:
        logger.info("SMTP not configured; password reset message skipped for %s", to_email)
    return sent
