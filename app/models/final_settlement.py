"""Full and final settlement of an employee who leaves, and its settings
(services/final_settlement)."""
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin
from app.models.json_type import JSONType

FS_DRAFT = "DRAFT"
FS_PENDING_APPROVAL = "PENDING_APPROVAL"
FS_APPROVED = "APPROVED"
FS_PAID = "PAID"
FS_CANCELLED = "CANCELLED"
FS_STATUSES = (FS_DRAFT, FS_PENDING_APPROVAL, FS_APPROVED, FS_PAID, FS_CANCELLED)
FS_OPEN_STATUSES = (FS_DRAFT, FS_PENDING_APPROVAL, FS_APPROVED, FS_PAID)

BASIS_BASIC_DA_26 = "BASIC_DA_26"
BASIS_GROSS_30 = "GROSS_30"
ENCASHMENT_BASES = (BASIS_BASIC_DA_26, BASIS_GROSS_30)

SETTINGS_DEFAULTS = {
    "encashable_leave_codes": ["EL"],
    "encashment_basis": BASIS_BASIC_DA_26,
    # The basic + DA lines of the pay groups' definitions; WAGES is the wage
    # line of the daily-wage groups (CCTV, ESFAS, MCBS).
    "basic_da_codes": ["BASIC", "DA", "BASIC_DA", "WAGES"],
    "default_notice_days": 30,
    "gratuity_cap": Decimal("2000000"),
}


class FinalSettlementSettings(Base, TimestampMixin):
    __tablename__ = "final_settlement_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    encashable_leave_codes: Mapped[list[Any]] = mapped_column(JSONType, nullable=False, default=list)
    encashment_basis: Mapped[str] = mapped_column(String(20), nullable=False, default=BASIS_BASIC_DA_26)
    basic_da_codes: Mapped[list[Any]] = mapped_column(JSONType, nullable=False, default=list)
    default_notice_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    gratuity_cap: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)
    updated_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)


class FinalSettlement(Base, TimestampMixin):
    __tablename__ = "final_settlements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    resignation_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    last_working_day: Mapped[date] = mapped_column(Date, nullable=False)
    notice_period_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notice_served_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notice_recovery_waived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    waiver_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    # HR-entered LOP for the final month, used when attendance was not processed.
    lop_days: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    monthly_basic_da_override: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    monthly_gross_override: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # [{id, code, label, type EARNING|DEDUCTION, amount, basis, manual, notes}]
    lines: Mapped[list[Any]] = mapped_column(JSONType, nullable=False, default=list)
    # Figures the lines were worked out from (service length, monthly rates, ...).
    basis: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    warnings: Mapped[list[Any]] = mapped_column(JSONType, nullable=False, default=list)
    total_earnings: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    total_deductions: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    # Negative = the employee owes the company.
    net_payable: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default=FS_DRAFT, index=True)
    calculated_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    calculated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    payment_reference: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    cancelled_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)

    employee = relationship("Employee")
