"""Bank account change requests: an employee asks to replace the salary bank
account held in employee_bank_accounts; HR approves or rejects it directly
(no reporting-manager step). Approval copies the requested details into the
existing employee bank record in the same transaction.

The requested account number is encrypted at rest, the previous details are
kept as an encrypted snapshot, and the proof document is stored encrypted in
a deferred column so list queries never load it.
"""
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import DateTime, ForeignKey, Index, Integer, LargeBinary, String, Text, text
from sqlalchemy.orm import Mapped, deferred, mapped_column, relationship

from app.core.crypto import EncryptedString
from app.models.base import Base, TimestampMixin
from app.models.json_type import JSONType

BC_PENDING_HR = "PENDING_HR"
BC_APPROVED = "APPROVED"
BC_REJECTED = "REJECTED"
BC_STATUSES = (BC_PENDING_HR, BC_APPROVED, BC_REJECTED)

DOC_CANCELLED_CHEQUE = "CANCELLED_CHEQUE"
DOC_PASSBOOK = "BANK_PASSBOOK"
DOC_BANK_STATEMENT = "BANK_STATEMENT"
DOC_TYPES = (DOC_CANCELLED_CHEQUE, DOC_PASSBOOK, DOC_BANK_STATEMENT)
DOC_LABELS = {
    DOC_CANCELLED_CHEQUE: "Cancelled cheque",
    DOC_PASSBOOK: "Bank passbook",
    DOC_BANK_STATEMENT: "Bank statement",
}


class BankChangeRequest(Base, TimestampMixin):
    __tablename__ = "bank_change_requests"
    __table_args__ = (
        Index("ix_bank_change_requests_status_submitted", "status", "submitted_at"),
        # An employee has at most one pending request.
        Index(
            "uq_bank_change_requests_one_pending", "employee_id", unique=True,
            postgresql_where=text("status = 'PENDING_HR'"),
            sqlite_where=text("status = 'PENDING_HR'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_no: Mapped[str] = mapped_column(String(30), unique=True, nullable=False, index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    # The bank record this request replaces; NULL when the employee had none.
    bank_account_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employee_bank_accounts.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(15), nullable=False, default=BC_PENDING_HR, index=True)

    # Previous details as JSON with the account number encrypted (enc:v1:...).
    old_bank_details_snapshot: Mapped[Optional[Any]] = mapped_column(JSONType, nullable=True)

    new_account_holder_name: Mapped[str] = mapped_column(String(150), nullable=False)
    new_bank_name: Mapped[str] = mapped_column(String(150), nullable=False)
    # Encrypted at rest (app/core/crypto.py); APIs return it masked.
    new_account_number: Mapped[str] = mapped_column(EncryptedString, nullable=False)
    new_ifsc_code: Mapped[str] = mapped_column(String(11), nullable=False)
    new_branch_name: Mapped[str] = mapped_column(String(150), nullable=False)

    proof_document_type: Mapped[str] = mapped_column(String(20), nullable=False)
    proof_document_name: Mapped[str] = mapped_column(String(200), nullable=False)
    proof_document_content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    proof_document_size: Mapped[int] = mapped_column(Integer, nullable=False)
    # Encrypted bytes (app.core.crypto.encrypt_bytes); never returned by list or detail APIs.
    proof_document_data: Mapped[Optional[bytes]] = deferred(mapped_column(LargeBinary, nullable=True))

    employee_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    hr_remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    employee = relationship("Employee", foreign_keys=[employee_id])
    reviewer = relationship("AdminUser", foreign_keys=[reviewed_by])
