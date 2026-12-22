"""Email one-time codes for personal-email sign-in.

A valid code proves the person controls the mailbox. It is NOT authorisation:
HRMS access still needs an approved AccessRequest (access_requests.py).

Codes are random six-digit numbers, stored only as an HMAC, valid for
EMAIL_OTP_EXPIRE_MINUTES, usable once, and locked after
EMAIL_OTP_MAX_ATTEMPTS wrong guesses. Requesting a new code invalidates the
previous one. Every refusal (bad address, cooldown, rate limit) is silent so
callers can answer with one generic message.
"""
import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.email import STATUS_FAILED, STATUS_SENT
from app.models.email_otp import EmailOtp
from app.services.email import template
from app.services.email.outbox import deliver, queue, sanitize_error
from app.services.email.settings import can_send, email_settings
from app.services.microsoft_guest_invitations import is_valid_email

logger = logging.getLogger(__name__)

OTP_LENGTH = 6
CATEGORY = "LOGIN_OTP"
REDACTED = "[sign-in code removed after delivery]"


def normalize_email(email: Optional[str]) -> str:
    return (email or "").strip().lower()


def _secret() -> bytes:
    return (settings.EMAIL_OTP_SECRET or settings.JWT_SECRET_KEY).encode("utf-8")


def _hmac(value: str) -> str:
    return hmac.new(_secret(), value.encode("utf-8"), hashlib.sha256).hexdigest()


def hash_otp(email: str, otp: str) -> str:
    # Bound to the email so a code is never valid for another address.
    return _hmac(f"otp:{email}:{otp}")


def hash_ip(ip: Optional[str]) -> str:
    return _hmac(f"ip:{ip or 'unknown'}")


def generate_otp() -> str:
    return f"{secrets.randbelow(10 ** OTP_LENGTH):0{OTP_LENGTH}d}"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _send(db: Session, email: str, otp: str) -> None:
    from app.services.access_requests import product_name

    minutes = settings.EMAIL_OTP_EXPIRE_MINUTES
    subject = f"Your {product_name(db)} sign-in code"
    html, text = template.render(
        db,
        subject,
        [f"Your one-time sign-in code is {otp}.",
         f"It expires in {minutes} minutes and can be used once."],
        note="If you did not request this code, you can ignore this email. Never share it with anyone.",
    )
    message = queue(db, email, subject, html, text, category=CATEGORY)
    email_cfg = email_settings(db)
    if not can_send(email_cfg):
        message.status = STATUS_FAILED
        message.last_error = "Email sending is not enabled."
        logger.warning("Sign-in code not sent: email sending is not enabled in Settings > Email.")
    else:
        message.attempts = 1
        try:
            deliver(db, email_cfg, message)
            message.status = STATUS_SENT
            message.sent_at = datetime.now(timezone.utc)
        except Exception as exc:  # noqa: BLE001 - recorded on the message, never shown to the caller
            message.status = STATUS_FAILED
            message.last_error = sanitize_error(exc, email_cfg)
            logger.warning("Sign-in code email failed: %s", message.last_error)
    # An expired or undelivered code is useless; do not keep it in the outbox.
    message.html = REDACTED
    message.text = REDACTED


def request_otp(db: Session, email: str, ip: Optional[str]) -> bool:
    """Creates and emails a code when allowed. True when one was issued."""
    email = normalize_email(email)
    if not is_valid_email(email):
        return False

    now = datetime.now(timezone.utc)
    ip_hash = hash_ip(ip)
    db.query(EmailOtp).filter(EmailOtp.created_at < now - timedelta(hours=24)).delete(synchronize_session=False)

    hour_ago = now - timedelta(hours=1)
    ip_count = db.query(func.count(EmailOtp.id)).filter(
        EmailOtp.ip_hash == ip_hash, EmailOtp.created_at >= hour_ago).scalar()
    email_count = db.query(func.count(EmailOtp.id)).filter(
        EmailOtp.email == email, EmailOtp.created_at >= hour_ago).scalar()
    latest = db.query(func.max(EmailOtp.created_at)).filter(EmailOtp.email == email).scalar()
    cooling_down = latest is not None and _aware(latest) > now - timedelta(seconds=settings.EMAIL_OTP_RESEND_SECONDS)

    if (ip_count >= settings.EMAIL_OTP_IP_LIMIT_PER_HOUR
            or email_count >= settings.EMAIL_OTP_EMAIL_LIMIT_PER_HOUR
            or cooling_down):
        db.commit()
        return False

    db.query(EmailOtp).filter(EmailOtp.email == email, EmailOtp.used_at.is_(None)).update(
        {EmailOtp.used_at: now}, synchronize_session=False)

    otp = generate_otp()
    db.add(EmailOtp(
        email=email, otp_hash=hash_otp(email, otp), ip_hash=ip_hash,
        expires_at=now + timedelta(minutes=settings.EMAIL_OTP_EXPIRE_MINUTES),
    ))
    _send(db, email, otp)
    db.commit()
    return True


def verify_otp(db: Session, email: str, otp: str) -> bool:
    """True once for a correct, unexpired, unused code."""
    email = normalize_email(email)
    otp = (otp or "").strip()
    now = datetime.now(timezone.utc)

    row = (db.query(EmailOtp)
           .filter(EmailOtp.email == email, EmailOtp.used_at.is_(None))
           .order_by(EmailOtp.id.desc()).with_for_update().first())
    if row is None or _aware(row.expires_at) <= now:
        db.rollback()
        return False

    row.attempts += 1
    matches = (len(otp) == OTP_LENGTH and otp.isdigit()
               and hmac.compare_digest(row.otp_hash, hash_otp(email, otp)))
    if matches:
        row.used_at = now
    elif row.attempts >= settings.EMAIL_OTP_MAX_ATTEMPTS:
        row.used_at = now
    db.commit()
    return matches
