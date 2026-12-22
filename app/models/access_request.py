"""Administrator approval of sign-in methods that HRMS cannot trust on its own:
a personal email proven with a one-time code, or a Microsoft work account
that is not yet linked to an HRMS login. One row per (email, method); the
decision history is kept on the row and in the audit log."""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, _utcnow

METHOD_EMAIL_OTP = "EMAIL_OTP"
METHOD_MICROSOFT = "MICROSOFT"
AUTH_METHODS = (METHOD_EMAIL_OTP, METHOD_MICROSOFT)

STATUS_PENDING = "PENDING"
STATUS_APPROVED = "APPROVED"
STATUS_REJECTED = "REJECTED"
STATUS_REVOKED = "REVOKED"
ACCESS_STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_REVOKED)


class AccessRequest(Base, TimestampMixin):
    __tablename__ = "access_requests"
    __table_args__ = (
        UniqueConstraint("email", "auth_method", name="uq_access_requests_email_method"),
        Index("ix_access_requests_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(254), nullable=False, index=True)
    auth_method: Mapped[str] = mapped_column(String(20), nullable=False)
    # Null until HR matches an unknown email to an existing employee.
    employee_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), nullable=True, index=True
    )
    microsoft_tenant_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    microsoft_object_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=STATUS_PENDING)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    # Kept so history still shows who decided after that login is removed.
    decided_by_username: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    decision_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
