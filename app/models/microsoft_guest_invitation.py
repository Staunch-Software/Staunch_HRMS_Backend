from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class MicrosoftGuestInvitation(Base, TimestampMixin):
    """One row per employee: the employee -> Microsoft guest identity mapping.

    ``status`` describes the mapping (``PendingAcceptance`` / ``Completed`` are
    the only values guest login accepts). The ``attempt_*`` columns describe the
    most recent Graph invitation attempt. They are separate so a re-send that
    fails or has an unknown outcome never disables or overwrites a mapping that
    is already valid.

    ``attempt_version`` is increased by every new attempt. Whoever finishes an
    attempt must present the version it reserved; a slower, older attempt finds
    a different version and its result is discarded.
    """

    __tablename__ = "microsoft_guest_invitations"
    __table_args__ = (
        UniqueConstraint(
            "invitation_id",
            name="uq_microsoft_guest_invitation_id",
        ),
        UniqueConstraint(
            "guest_object_id",
            name="uq_microsoft_guest_object_id",
        ),
        Index(
            "ix_microsoft_guest_employee_status",
            "employee_id",
            "status",
        ),
        # The database itself allows at most one in-flight attempt per employee.
        Index(
            "uq_microsoft_guest_one_inflight_per_employee",
            "employee_id",
            unique=True,
            postgresql_where=text("attempt_state = 'Creating'"),
            sqlite_where=text("attempt_state = 'Creating'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    employee_id: Mapped[int] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )

    admin_user_id: Mapped[int] = mapped_column(
        ForeignKey("admin_users.id", ondelete="CASCADE"),
        nullable=False,
    )

    email: Mapped[str] = mapped_column(String(255), nullable=False)

    invitation_id: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    guest_object_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        nullable=True,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="PendingAcceptance",
    )

    invited_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # --- latest Graph attempt -------------------------------------------------
    # Creating | Succeeded | Failed | Unknown | NeedsReview
    attempt_state: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="Succeeded",
        server_default="Succeeded",
    )
    attempt_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    attempt_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    # Short machine code such as "timeout"; never an email or a Graph body.
    last_error_code: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
    )
