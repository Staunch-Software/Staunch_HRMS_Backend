"""Appointment letter data models.

The service layer must authorize manager actions by matching the acting
AdminUser.employee_id to assigned_manager_employee_id, and require HR
authorization for HR approval and publication. It must also permit a
superseding version only for a rejected lower-numbered version of the same
letter; increasing version numbers makes that chain acyclic. User foreign keys
use SET NULL on deletion; username snapshots preserve version creator, event,
and template approval attribution.
"""

from datetime import datetime
import re
from typing import Any, Optional

from sqlalchemy import (
    BigInteger,
    and_,
    CheckConstraint,
    DateTime,
    event,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    inspect,
    Integer,
    select,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, foreign, mapped_column, relationship, remote

from app.models.base import Base, TimestampMixin, _utcnow
from app.models.json_type import JSONType

LETTER_DRAFT = "DRAFT"
LETTER_PENDING_MANAGER = "PENDING_MANAGER"
LETTER_PENDING_HR = "PENDING_HR"
LETTER_APPROVED = "APPROVED"
LETTER_REJECTED = "REJECTED"
LETTER_PUBLISHED = "PUBLISHED"

LETTER_STATUSES = (
    LETTER_DRAFT,
    LETTER_PENDING_MANAGER,
    LETTER_PENDING_HR,
    LETTER_APPROVED,
    LETTER_REJECTED,
    LETTER_PUBLISHED,
)

SOURCE_TEMPLATE = "TEMPLATE"
SOURCE_UPLOAD = "UPLOAD"
SOURCE_TYPES = (SOURCE_TEMPLATE, SOURCE_UPLOAD)

TEMPLATE_DRAFT = "DRAFT"
TEMPLATE_APPROVED = "APPROVED"
TEMPLATE_RETIRED = "RETIRED"
TEMPLATE_STATUSES = (TEMPLATE_DRAFT, TEMPLATE_APPROVED, TEMPLATE_RETIRED)


class AppointmentLetter(Base, TimestampMixin):
    __tablename__ = "appointment_letters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[int] = mapped_column(
        ForeignKey("employees.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True, index=True
    )

    employee = relationship("Employee", foreign_keys=[employee_id])
    created_by = relationship("AdminUser", foreign_keys=[created_by_user_id])
    versions: Mapped[list["AppointmentLetterVersion"]] = relationship(
        back_populates="letter", passive_deletes="all"
    )


class AppointmentLetterTemplate(Base, TimestampMixin):
    __tablename__ = "appointment_letter_templates"
    __table_args__ = (
        UniqueConstraint("template_code", "version_number", name="uq_appointment_letter_template_version"),
        CheckConstraint("version_number > 0", name="ck_appointment_letter_template_version_positive"),
        CheckConstraint(
            "status IN ('DRAFT', 'APPROVED', 'RETIRED')",
            name="ck_appointment_letter_template_status",
        ),
        CheckConstraint(
            "status != 'APPROVED' OR "
            "(approved_at IS NOT NULL AND approved_by_username IS NOT NULL "
            "AND length(trim(approved_by_username)) > 0)",
            name="ck_appointment_letter_template_approval",
        ),
        CheckConstraint("length(content_sha256) = 64", name="ck_appointment_letter_template_hash_length"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    template_code: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=TEMPLATE_DRAFT, index=True)
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    approved_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    approved_by_username: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_by = relationship("AdminUser", foreign_keys=[created_by_user_id])
    approved_by = relationship("AdminUser", foreign_keys=[approved_by_user_id])
    versions: Mapped[list["AppointmentLetterVersion"]] = relationship(
        back_populates="template", passive_deletes="all"
    )


class AppointmentLetterVersion(Base, TimestampMixin):
    __tablename__ = "appointment_letter_versions"
    __table_args__ = (
        UniqueConstraint("letter_id", "version_number", name="uq_appointment_letter_version_number"),
        UniqueConstraint("id", "letter_id", name="uq_appointment_letter_version_id_letter"),
        ForeignKeyConstraint(
            ["supersedes_version_id", "letter_id"],
            ["appointment_letter_versions.id", "appointment_letter_versions.letter_id"],
            name="fk_appointment_letter_version_supersedes_same_letter",
            ondelete="RESTRICT",
        ),
        CheckConstraint("version_number > 0", name="ck_appointment_letter_version_positive"),
        CheckConstraint(
            "supersedes_version_id IS NULL OR supersedes_version_id != id",
            name="ck_appointment_letter_version_not_self_superseded",
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'PENDING_MANAGER', 'PENDING_HR', 'APPROVED', 'REJECTED', 'PUBLISHED')",
            name="ck_appointment_letter_version_status",
        ),
        CheckConstraint(
            "source_type IN ('TEMPLATE', 'UPLOAD')",
            name="ck_appointment_letter_version_source",
        ),
        CheckConstraint(
            "(source_type = 'TEMPLATE' AND template_id IS NOT NULL "
            "AND template_version_number IS NOT NULL AND template_content_sha256 IS NOT NULL "
            "AND template_content_snapshot IS NOT NULL) "
            "OR (source_type = 'UPLOAD' AND template_id IS NULL "
            "AND template_version_number IS NULL AND template_content_sha256 IS NULL "
            "AND template_content_snapshot IS NULL)",
            name="ck_appointment_letter_version_template_source",
        ),
        CheckConstraint(
            "(pdf_storage_key IS NULL AND pdf_filename IS NULL AND pdf_mime_type IS NULL "
            "AND pdf_size_bytes IS NULL AND pdf_sha256 IS NULL) "
            "OR (pdf_storage_key IS NOT NULL AND pdf_filename IS NOT NULL "
            "AND pdf_mime_type IS NOT NULL AND pdf_mime_type = 'application/pdf' "
            "AND pdf_size_bytes IS NOT NULL AND pdf_size_bytes > 0 "
            "AND pdf_sha256 IS NOT NULL AND length(pdf_sha256) = 64)",
            name="ck_appointment_letter_version_pdf_metadata",
        ),
        CheckConstraint(
            "status = 'DRAFT' OR (submitted_at IS NOT NULL AND assigned_manager_employee_id IS NOT NULL "
            "AND pdf_storage_key IS NOT NULL)",
            name="ck_appointment_letter_version_submission",
        ),
        CheckConstraint(
            "status NOT IN ('PENDING_HR', 'APPROVED', 'PUBLISHED', 'REJECTED') "
            "OR manager_action_at IS NOT NULL",
            name="ck_appointment_letter_version_manager_action",
        ),
        CheckConstraint(
            "status NOT IN ('APPROVED', 'PUBLISHED') "
            "OR hr_action_at IS NOT NULL",
            name="ck_appointment_letter_version_hr_action",
        ),
        CheckConstraint(
            "status != 'PUBLISHED' OR published_at IS NOT NULL",
            name="ck_appointment_letter_version_publication",
        ),
        Index(
            "ix_appointment_letter_versions_manager_status",
            "assigned_manager_employee_id",
            "status",
        ),
        Index("ix_appointment_letter_versions_letter_status", "letter_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    letter_id: Mapped[int] = mapped_column(
        ForeignKey("appointment_letters.id", ondelete="RESTRICT"), nullable=False
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    supersedes_version_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=LETTER_DRAFT, index=True)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)

    template_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("appointment_letter_templates.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    template_version_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    template_content_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    template_content_snapshot: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    employee_details_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict
    )
    # Snapshot includes currency, effective date, and monthly/annual totals and component lists.
    compensation_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict
    )
    employment_terms_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict
    )

    pdf_storage_key: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, unique=True)
    pdf_filename: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    pdf_mime_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    pdf_size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    pdf_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    pdf_snapshot_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    preview_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    assigned_manager_employee_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="RESTRICT"), nullable=True
    )
    # Service authorization must match the acting AdminUser.employee_id to this employee.
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    created_by_name_snapshot: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    manager_action_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    manager_action_by_name_snapshot: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    manager_action_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    manager_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    hr_action_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    hr_action_by_name_snapshot: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    hr_action_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    hr_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    published_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    published_by_name_snapshot: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    letter = relationship("AppointmentLetter", back_populates="versions")
    template = relationship("AppointmentLetterTemplate", back_populates="versions")
    supersedes_version = relationship(
        "AppointmentLetterVersion",
        primaryjoin=lambda: and_(
            foreign(AppointmentLetterVersion.supersedes_version_id) == remote(AppointmentLetterVersion.id),
            AppointmentLetterVersion.letter_id == remote(AppointmentLetterVersion.letter_id),
        ),
        remote_side=lambda: [AppointmentLetterVersion.id, AppointmentLetterVersion.letter_id],
        foreign_keys=lambda: [AppointmentLetterVersion.supersedes_version_id],
    )
    assigned_manager = relationship("Employee", foreign_keys=[assigned_manager_employee_id])
    created_by = relationship("AdminUser", foreign_keys=[created_by_user_id])
    manager_action_by = relationship("AdminUser", foreign_keys=[manager_action_by_user_id])
    hr_action_by = relationship("AdminUser", foreign_keys=[hr_action_by_user_id])
    published_by = relationship("AdminUser", foreign_keys=[published_by_user_id])
    events: Mapped[list["AppointmentLetterEvent"]] = relationship(
        back_populates="version", passive_deletes="all"
    )


class AppointmentLetterEvent(Base):
    __tablename__ = "appointment_letter_events"
    __table_args__ = (
        Index("ix_appointment_letter_events_version_created", "version_id", "created_at"),
        CheckConstraint(
            "from_status IS NULL OR from_status IN "
            "('DRAFT', 'PENDING_MANAGER', 'PENDING_HR', 'APPROVED', 'REJECTED', 'PUBLISHED')",
            name="ck_appointment_letter_event_from_status",
        ),
        CheckConstraint(
            "to_status IS NULL OR to_status IN "
            "('DRAFT', 'PENDING_MANAGER', 'PENDING_HR', 'APPROVED', 'REJECTED', 'PUBLISHED')",
            name="ck_appointment_letter_event_to_status",
        ),
        CheckConstraint(
            "actor_user_id IS NULL OR actor_username IS NOT NULL",
            name="ck_appointment_letter_event_actor_username",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version_id: Mapped[int] = mapped_column(
        ForeignKey("appointment_letter_versions.id", ondelete="RESTRICT"), nullable=False
    )
    actor_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    actor_username: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    from_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    to_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(150), nullable=True, unique=True)
    details: Mapped[Optional[Any]] = mapped_column(JSONType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    version = relationship("AppointmentLetterVersion", back_populates="events")
    actor = relationship("AdminUser", foreign_keys=[actor_user_id])


@event.listens_for(AppointmentLetterVersion, "before_insert")
def _snapshot_version_creator(mapper, connection, version: AppointmentLetterVersion) -> None:
    from app.models.user import AdminUser

    if any(
        getattr(version, name) is not None
        for name in (
            "manager_action_by_name_snapshot",
            "hr_action_by_name_snapshot",
            "published_by_name_snapshot",
        )
    ):
        raise ValueError("A new version cannot contain decision actor snapshots.")
    if version.created_by_user_id is None:
        if version.created_by_name_snapshot is not None:
            raise ValueError("A creator name requires a creator account.")
        return
    username = connection.execute(
        select(AdminUser.username).where(AdminUser.id == version.created_by_user_id)
    ).scalar_one_or_none()
    if username is None:
        raise ValueError("The Appointment Letter creator does not exist.")
    if version.created_by_name_snapshot not in (None, username):
        raise ValueError("The Appointment Letter creator snapshot does not match the account.")
    version.created_by_name_snapshot = username


@event.listens_for(AppointmentLetterVersion, "before_update")
def _invalidate_draft_pdf_binding(mapper, connection, version: AppointmentLetterVersion) -> None:
    state = inspect(version)
    if state.attrs.created_by_name_snapshot.history.has_changes():
        raise ValueError("The Appointment Letter creator snapshot is immutable.")
    if state.attrs.created_by_user_id.history.has_changes():
        raise ValueError("The Appointment Letter creator cannot be changed directly.")
    if state.attrs.preview_revision.history.has_changes():
        raise ValueError("The preview revision cannot be changed directly.")
    if state.attrs.supersedes_version_id.history.has_changes():
        old_predecessor = connection.execute(
            select(AppointmentLetterVersion.supersedes_version_id)
            .where(AppointmentLetterVersion.id == version.id)
        ).scalar_one()
        if old_predecessor is not None and version.supersedes_version_id is None:
            raise ValueError("A correction cannot remove its rejected predecessor.")
    _snapshot_decision_actors(connection, version, state)
    if state.attrs.status.history.has_changes():
        old_status, binding = connection.execute(
            select(AppointmentLetterVersion.status, AppointmentLetterVersion.pdf_snapshot_sha256)
            .where(AppointmentLetterVersion.id == version.id)
        ).one()
        if (
            old_status != LETTER_DRAFT
            and version.status not in (old_status, LETTER_REJECTED)
            and (not isinstance(binding, str) or re.fullmatch(r"[a-f0-9]{64}", binding) is None)
        ):
            raise ValueError("The submitted PDF has no valid snapshot binding and is quarantined.")
    if version.status != LETTER_DRAFT:
        return
    revision_fields = (
        "letter_id", "version_number", "supersedes_version_id", "source_type",
        "template_id", "template_version_number", "template_content_sha256",
        "template_content_snapshot", "employee_details_snapshot", "compensation_snapshot",
        "employment_terms_snapshot", "pdf_storage_key", "pdf_filename", "pdf_mime_type",
        "pdf_size_bytes", "pdf_sha256", "pdf_snapshot_sha256",
    )
    if connection.dialect.name != "postgresql" and any(
        state.attrs[name].history.has_changes() for name in revision_fields
    ):
        version.preview_revision += 1
    if state.attrs.pdf_storage_key.history.has_changes():
        return
    if any(
        state.attrs[name].history.has_changes()
        for name in (
            "source_type",
            "template_id",
            "template_version_number",
            "template_content_sha256",
            "template_content_snapshot",
            "employee_details_snapshot",
            "compensation_snapshot",
            "employment_terms_snapshot",
        )
    ):
        version.pdf_snapshot_sha256 = None


def _snapshot_decision_actors(connection, version: AppointmentLetterVersion, state) -> None:
    from app.models.user import AdminUser

    fields = (
        ("manager_action_by_user_id", "manager_action_by_name_snapshot"),
        ("hr_action_by_user_id", "hr_action_by_name_snapshot"),
        ("published_by_user_id", "published_by_name_snapshot"),
    )
    for actor_field, name_field in fields:
        actor_changed = state.attrs[actor_field].history.has_changes()
        name_changed = state.attrs[name_field].history.has_changes()
        if not actor_changed and not name_changed:
            continue
        old_actor, old_name = connection.execute(
            select(
                getattr(AppointmentLetterVersion, actor_field),
                getattr(AppointmentLetterVersion, name_field),
            ).where(AppointmentLetterVersion.id == version.id)
        ).one()
        actor_id = getattr(version, actor_field)
        if actor_changed:
            if old_actor is not None or actor_id is None or old_name is not None:
                raise ValueError("A decision actor cannot be changed directly.")
            username = connection.execute(
                select(AdminUser.username).where(AdminUser.id == actor_id)
            ).scalar_one_or_none()
            if username is None or getattr(version, name_field) not in (None, username):
                raise ValueError("The decision actor snapshot does not match the account.")
            setattr(version, name_field, username)
        elif name_changed:
            raise ValueError("A decision actor snapshot is immutable.")
