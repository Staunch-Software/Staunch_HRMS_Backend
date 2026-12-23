"""Outgoing email: the singleton SMTP / event settings (Settings > Email) and
the outbox. Requests only queue EmailMessage rows; the background job in
app.services.email.scheduler sends them."""
from datetime import date, datetime
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedString
from app.models.base import Base, TimestampMixin, _utcnow

SECURITY_STARTTLS = "STARTTLS"
SECURITY_SSL = "SSL"
SECURITY_NONE = "NONE"
SECURITY_MODES = (SECURITY_STARTTLS, SECURITY_SSL, SECURITY_NONE)

STATUS_QUEUED = "QUEUED"
STATUS_SENT = "SENT"
STATUS_FAILED = "FAILED"
# Never sent: there was nothing to send to (kept as a record, the outbox job ignores it).
STATUS_SKIPPED = "SKIPPED"
MESSAGE_STATUSES = (STATUS_QUEUED, STATUS_SENT, STATUS_FAILED, STATUS_SKIPPED)
MAX_ATTEMPTS = 3
MAX_SENDERS = 20

CATEGORY_ANNOUNCEMENT = "HR_ANNOUNCEMENT"
CATEGORY_HR_MESSAGE = "HR_MESSAGE"

EMAIL_DEFAULTS = {
    "enabled": False,
    "host": "smtp.office365.com",
    "port": 587,
    "security": SECURITY_STARTTLS,
    "username": None,
    "from_address": None,
    "from_name": "Staunch HRMS",
    "reply_to": None,
    "notify_request_submitted": True,
    "notify_request_decided": True,
    "payslip_on_release": False,
    "manager_daily_reminder": True,
    "reminder_time": "09:30",
    "hr_daily_summary": True,
}


class EmailSettings(Base, TimestampMixin):
    __tablename__ = "email_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    host: Mapped[str] = mapped_column(String(200), nullable=False, default="smtp.office365.com")
    port: Mapped[int] = mapped_column(Integer, nullable=False, default=587)
    security: Mapped[str] = mapped_column(String(10), nullable=False, default=SECURITY_STARTTLS)
    username: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Encrypted at rest; never returned by the API (has_password instead).
    password: Mapped[Optional[str]] = mapped_column(EncryptedString, nullable=True)
    from_address: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    from_name: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    reply_to: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    notify_request_submitted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notify_request_decided: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    payslip_on_release: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    manager_daily_reminder: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # HH:MM server local time; used by both daily emails.
    reminder_time: Mapped[str] = mapped_column(String(5), nullable=False, default="09:30")
    hr_daily_summary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Days the daily emails last ran, so each runs once a day.
    last_manager_reminder_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    last_hr_summary_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    updated_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)


class EmailSender(Base, TimestampMixin):
    """An extra mailbox of this customer that HR may send from. The main
    mailbox (EmailSettings.from_address) is not listed here."""
    __tablename__ = "email_senders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Stored lower case.
    address: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(150), nullable=False)
    # At most one: one-to-one HR messages are sent from it (else the main mailbox).
    use_for_direct: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)


class EmailMessage(Base):
    __tablename__ = "email_messages"
    __table_args__ = (
        Index("ix_email_messages_status_id", "status", "id"),
        Index("ix_email_messages_related", "related_type", "related_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    to_address: Mapped[str] = mapped_column(String(255), nullable=False)
    # One of the EmailSender addresses; blank means the main mailbox.
    sender_address: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    cc: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    subject: Mapped[str] = mapped_column(String(300), nullable=False)
    html: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attachment_filename: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    attachment_data: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    # Regenerated at send time instead of stored, e.g. "payslip:<run_id>:<employee_id>".
    attachment_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=STATUS_QUEUED)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    category: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    related_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    related_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    employee_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), nullable=True, index=True)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
