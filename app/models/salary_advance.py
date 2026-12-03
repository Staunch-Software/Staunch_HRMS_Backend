"""Salary advances and their recovery (services/advances.py).

An advance is recovered in monthly installments as an ADVANCE_RECOVERY
deduction in pay-group payroll runs, or in one go by a final settlement.
A recovery written by a run is PROVISIONAL until the run is approved.
"""
from datetime import date
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import Date, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin
from app.models.json_type import JSONType

ADVANCE_ACTIVE = "ACTIVE"
ADVANCE_CLOSED = "CLOSED"
ADVANCE_CANCELLED = "CANCELLED"
ADVANCE_STATUSES = (ADVANCE_ACTIVE, ADVANCE_CLOSED, ADVANCE_CANCELLED)

RECOVERY_PROVISIONAL = "PROVISIONAL"
RECOVERY_FINAL = "FINAL"


class SalaryAdvance(Base, TimestampMixin):
    __tablename__ = "salary_advances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    given_on: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    # First payroll month (YYYY-MM) that recovers it.
    recovery_start: Mapped[str] = mapped_column(String(7), nullable=False)
    installment_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    # Set when HR gave a number of installments instead of an amount.
    installments: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=ADVANCE_ACTIVE, index=True)
    skip_months: Mapped[list[Any]] = mapped_column(JSONType, nullable=False, default=list)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    closed_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # "system" when closed because it was fully recovered.
    closed_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    close_note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    employee = relationship("Employee")
    recoveries: Mapped[list["AdvanceRecovery"]] = relationship(
        back_populates="advance", cascade="all, delete-orphan", order_by="AdvanceRecovery.month"
    )


class AdvanceRecovery(Base, TimestampMixin):
    """One recovery: from a payroll run, a final settlement, or (neither set)
    repaid outside payroll and recorded when HR closed the advance."""

    __tablename__ = "advance_recoveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    advance_id: Mapped[int] = mapped_column(
        ForeignKey("salary_advances.id", ondelete="CASCADE"), nullable=False, index=True)
    payroll_run_id: Mapped[Optional[int]] = mapped_column(ForeignKey("payroll_runs.id"), nullable=True, index=True)
    settlement_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("final_settlements.id"), nullable=True, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    month: Mapped[str] = mapped_column(String(7), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=RECOVERY_PROVISIONAL)
    note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    advance = relationship("SalaryAdvance", back_populates="recoveries")
