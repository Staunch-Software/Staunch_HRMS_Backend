from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedString
from app.models.base import Base, TimestampMixin


class IciciCallback(Base, TimestampMixin):
    """Every packet ICICI posts to the callback URL, kept as received
    (decrypted when it came encrypted). The payload can hold account numbers,
    so it is stored encrypted at rest."""
    __tablename__ = "icici_callbacks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    source_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    encrypted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # ineft | upi | bulk | unknown
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    # Success | Failed | Pending | Unknown (the outcome the packet reports)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False, default="Unknown")
    reference: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    status_text: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    disbursement_batch_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("disbursement_batches.id"), nullable=True, index=True
    )
    payload: Mapped[Optional[str]] = mapped_column(EncryptedString, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
