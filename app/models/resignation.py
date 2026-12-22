"""Resignation and exit management: the request and its sequential approval
(reporting manager, then HR), the exit checklist, the relieving / experience
letters with their own approval chain, and a workflow history.

The Final Settlement is not duplicated here: services/resignation reads the
employee's settlement from final_settlements.
"""
from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, _utcnow
from app.models.json_type import JSONType

# --- request status ------------------------------------------------------------
RS_PENDING_MANAGER = "PENDING_MANAGER"
RS_REJECTED_BY_MANAGER = "REJECTED_BY_MANAGER"
RS_PENDING_HR = "PENDING_HR"
RS_REJECTED_BY_HR = "REJECTED_BY_HR"
RS_HR_APPROVED = "HR_APPROVED"
RS_EXIT_COMPLETED = "EXIT_COMPLETED"
RS_WITHDRAWN = "WITHDRAWN"
RS_STATUSES = (
    RS_PENDING_MANAGER, RS_REJECTED_BY_MANAGER, RS_PENDING_HR, RS_REJECTED_BY_HR, RS_HR_APPROVED,
    RS_EXIT_COMPLETED, RS_WITHDRAWN,
)
RS_LABELS = {
    RS_PENDING_MANAGER: "Pending manager approval",
    RS_REJECTED_BY_MANAGER: "Rejected by manager",
    RS_PENDING_HR: "Pending HR approval",
    RS_REJECTED_BY_HR: "Rejected by HR",
    RS_HR_APPROVED: "HR approved - exit in progress",
    RS_EXIT_COMPLETED: "Exit completed",
    RS_WITHDRAWN: "Withdrawn",
}
# One of these per employee at a time.
RS_OPEN = (RS_PENDING_MANAGER, RS_PENDING_HR, RS_HR_APPROVED)

# --- stage decisions -----------------------------------------------------------
STEP_PENDING = "PENDING"
STEP_APPROVED = "APPROVED"
STEP_REJECTED = "REJECTED"
# No reporting manager with an active login: the manager step does not apply.
STEP_SKIPPED = "SKIPPED"

# --- exit checklist ------------------------------------------------------------
CAT_HANDOVER = "HANDOVER"
CAT_WORK = "WORK"
CAT_ASSET = "ASSET"
CAT_ACCESS = "ACCESS"
EXIT_CATEGORIES = (CAT_HANDOVER, CAT_WORK, CAT_ASSET, CAT_ACCESS)
CATEGORY_LABELS = {
    CAT_HANDOVER: "Handover",
    CAT_WORK: "Pending work",
    CAT_ASSET: "Company assets",
    CAT_ACCESS: "System access",
}
ITEM_PENDING = "PENDING"
ITEM_COMPLETED = "COMPLETED"
ITEM_WAIVED = "WAIVED"
ITEM_STATUSES = (ITEM_PENDING, ITEM_COMPLETED, ITEM_WAIVED)
ITEM_DONE = (ITEM_COMPLETED, ITEM_WAIVED)

# --- documents -----------------------------------------------------------------
DOC_RELIEVING = "RELIEVING"
DOC_EXPERIENCE = "EXPERIENCE"
DOC_TYPES = (DOC_RELIEVING, DOC_EXPERIENCE)
DOC_LABELS = {DOC_RELIEVING: "Relieving Letter", DOC_EXPERIENCE: "Experience Letter"}

DS_DRAFT = "DRAFT"
DS_PENDING_MANAGER = "PENDING_MANAGER"
DS_REJECTED_BY_MANAGER = "REJECTED_BY_MANAGER"
DS_PENDING_HR = "PENDING_HR"
DS_REJECTED_BY_HR = "REJECTED_BY_HR"
DS_PUBLISHED = "PUBLISHED"
# Replaced by a newer version after a rejection or a regeneration.
DS_SUPERSEDED = "SUPERSEDED"
DS_STATUSES = (
    DS_DRAFT, DS_PENDING_MANAGER, DS_REJECTED_BY_MANAGER, DS_PENDING_HR, DS_REJECTED_BY_HR, DS_PUBLISHED,
    DS_SUPERSEDED,
)
DS_LABELS = {
    DS_DRAFT: "Draft",
    DS_PENDING_MANAGER: "Awaiting manager approval",
    DS_REJECTED_BY_MANAGER: "Rejected by manager",
    DS_PENDING_HR: "Awaiting HR final approval",
    DS_REJECTED_BY_HR: "Returned by HR",
    DS_PUBLISHED: "Published",
    DS_SUPERSEDED: "Superseded",
}

# Approval history of a document.
DA_SENT = "SENT_FOR_APPROVAL"
DA_APPROVED = "APPROVED"
DA_REJECTED = "REJECTED"
DA_PUBLISHED = "PUBLISHED"
STAGE_MANAGER = "MANAGER"
STAGE_HR = "HR"
STAGE_SUBMIT = "SUBMIT"


class ResignationRequest(Base, TimestampMixin):
    __tablename__ = "resignation_requests"
    __table_args__ = (
        Index("ix_resignation_requests_status_created", "status", "created_at"),
        # An employee has at most one open resignation.
        Index(
            "uq_resignation_requests_one_open", "employee_id", unique=True,
            postgresql_where=text("status IN ('PENDING_MANAGER', 'PENDING_HR', 'HR_APPROVED')"),
            sqlite_where=text("status IN ('PENDING_MANAGER', 'PENDING_HR', 'HR_APPROVED')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_no: Mapped[str] = mapped_column(String(30), unique=True, nullable=False, index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(25), nullable=False, index=True)

    resignation_date: Mapped[date] = mapped_column(Date, nullable=False)
    proposed_last_working_day: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    comments: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Reporting manager at submission; NULL when the manager step is skipped.
    manager_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), nullable=True, index=True
    )
    manager_status: Mapped[str] = mapped_column(String(10), nullable=False, default=STEP_PENDING)
    manager_action_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    manager_action_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    manager_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    hr_status: Mapped[str] = mapped_column(String(10), nullable=False, default=STEP_PENDING)
    hr_action_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    hr_action_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    hr_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Set by HR on approval; the official dates the exit runs to.
    confirmed_last_working_day: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    notice_period_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    notice_start_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    notice_end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    withdrawn_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    withdrawn_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    exit_completed_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    exit_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    employee = relationship("Employee", foreign_keys=[employee_id])
    manager = relationship("Employee", foreign_keys=[manager_id])
    exit_items: Mapped[list["ResignationExitItem"]] = relationship(
        back_populates="resignation", cascade="all, delete-orphan", order_by="ResignationExitItem.sort_order, "
                                                                            "ResignationExitItem.id")
    documents: Mapped[list["ResignationDocument"]] = relationship(
        back_populates="resignation", cascade="all, delete-orphan", order_by="ResignationDocument.id"
    )
    events: Mapped[list["ResignationEvent"]] = relationship(
        back_populates="resignation", cascade="all, delete-orphan", order_by="ResignationEvent.id"
    )


class ResignationEvent(Base):
    """Workflow history: every transition with who did it and their remarks."""

    __tablename__ = "resignation_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    resignation_id: Mapped[int] = mapped_column(
        ForeignKey("resignation_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event: Mapped[str] = mapped_column(String(40), nullable=False)
    from_status: Mapped[Optional[str]] = mapped_column(String(25), nullable=True)
    to_status: Mapped[Optional[str]] = mapped_column(String(25), nullable=True)
    actor_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    actor_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    resignation = relationship("ResignationRequest", back_populates="events")


class ResignationExitItem(Base, TimestampMixin):
    """One line of the exit checklist: handover, pending work, an asset to
    return or an access to remove."""

    __tablename__ = "resignation_exit_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    resignation_id: Mapped[int] = mapped_column(
        ForeignKey("resignation_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    category: Mapped[str] = mapped_column(String(10), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    responsible_employee_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), nullable=True
    )
    responsible_name: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=ITEM_PENDING)
    completed_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))

    resignation = relationship("ResignationRequest", back_populates="exit_items")
    responsible = relationship("Employee", foreign_keys=[responsible_employee_id])


class ResignationDocument(Base, TimestampMixin):
    """A relieving or experience letter. The PDF is stored here (never on
    disk) and served only through the authorised endpoints; it is visible to
    the employee only once PUBLISHED."""

    __tablename__ = "resignation_documents"
    __table_args__ = (
        UniqueConstraint("resignation_id", "doc_type", "version", name="uq_resignation_documents_version"),
        Index("ix_resignation_documents_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    resignation_id: Mapped[int] = mapped_column(
        ForeignKey("resignation_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    doc_type: Mapped[str] = mapped_column(String(12), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(25), nullable=False, default=DS_DRAFT)
    reference_no: Mapped[str] = mapped_column(String(40), nullable=False)
    # The HR-editable fields (letter date, signatory, additional text).
    fields: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    pdf_data: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    generated_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    generated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    manager_action_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    manager_action_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    manager_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    hr_action_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    hr_action_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    hr_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    resignation = relationship("ResignationRequest", back_populates="documents")
    approvals: Mapped[list["ResignationDocumentApproval"]] = relationship(
        back_populates="document", cascade="all, delete-orphan", order_by="ResignationDocumentApproval.id"
    )


class ResignationDocumentApproval(Base):
    """Each document decision, kept separately from the document's current
    state: stage, action, who, when and the remarks."""

    __tablename__ = "resignation_document_approvals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("resignation_documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage: Mapped[str] = mapped_column(String(10), nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    actor_employee_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), nullable=True
    )
    actor_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    document = relationship("ResignationDocument", back_populates="approvals")
