
from datetime import datetime
from sqlalchemy import DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, _utcnow


class MicrosoftGuestAttempt(Base, TimestampMixin):
    __tablename__ = "microsoft_guest_attempts"

    __table_args__ = (
        Index("ix_microsoft_guest_attempt_ip_time", "ip_hash", "created_at"),
        Index("ix_microsoft_guest_attempt_email_time", "email_hash", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # HMAC hashes only; never store the original email or IP address.
    ip_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    email_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
    )
