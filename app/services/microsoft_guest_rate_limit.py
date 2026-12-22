
import hashlib
import hmac
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.microsoft_guest_attempt import MicrosoftGuestAttempt


IP_LIMIT = 5
IP_WINDOW_MINUTES = 15

EMAIL_LIMIT = 3
EMAIL_WINDOW_MINUTES = 60


def _hash_value(value: str) -> str:
    secret = settings.JWT_SECRET_KEY

    if not secret or secret == "dev-only-secret-change-me":
        raise RuntimeError("A secure JWT secret must be configured.")

    return hmac.new(
        secret.encode("utf-8"),
        value.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _advisory_lock_key(value_hash: str) -> int:
    """Convert a hash into a signed 64-bit PostgreSQL lock key."""
    return int.from_bytes(
        bytes.fromhex(value_hash[:16]),
        byteorder="big",
        signed=True,
    )


def record_and_check_guest_invitation_attempt(
    db: Session,
    email: str,
    ip_address: str | None,
) -> bool:
    """Atomically record an attempt and enforce email and IP limits."""

    now = datetime.now(timezone.utc)

    email_hash = _hash_value((email or "").strip().lower())
    ip_hash = _hash_value(ip_address or "unknown")

    # Acquire both locks in a consistent order to avoid deadlocks.
    lock_keys = sorted({
        _advisory_lock_key(email_hash),
        _advisory_lock_key(ip_hash),
    })

    try:
        # Advisory locks are PostgreSQL-only; other databases (the SQLite
        # test database) skip them. The locks are transaction-scoped and are
        # released by the commit below, before any employee row is locked.
        if db.get_bind().dialect.name == "postgresql":
            for lock_key in lock_keys:
                db.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_key)"),
                    {"lock_key": lock_key},
                )

        # Remove attempt records older than 24 hours.
        retention_cutoff = now - timedelta(hours=24)

        db.query(MicrosoftGuestAttempt).filter(
            MicrosoftGuestAttempt.created_at < retention_cutoff
        ).delete(synchronize_session=False)

        ip_cutoff = now - timedelta(minutes=IP_WINDOW_MINUTES)
        email_cutoff = now - timedelta(minutes=EMAIL_WINDOW_MINUTES)

        ip_count = (
            db.query(func.count(MicrosoftGuestAttempt.id))
            .filter(
                MicrosoftGuestAttempt.ip_hash == ip_hash,
                MicrosoftGuestAttempt.created_at >= ip_cutoff,
            )
            .scalar()
        )

        email_count = (
            db.query(func.count(MicrosoftGuestAttempt.id))
            .filter(
                MicrosoftGuestAttempt.email_hash == email_hash,
                MicrosoftGuestAttempt.created_at >= email_cutoff,
            )
            .scalar()
        )

        # Record every attempt, including requests that exceed a limit.
        db.add(
            MicrosoftGuestAttempt(
                email_hash=email_hash,
                ip_hash=ip_hash,
                created_at=now,
            )
        )

        db.commit()

        return (
            ip_count < IP_LIMIT
            and email_count < EMAIL_LIMIT
        )

    except Exception:
        db.rollback()
        raise
