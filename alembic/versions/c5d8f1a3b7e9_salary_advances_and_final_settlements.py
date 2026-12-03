"""Salary advances, advance recoveries, final settlements and their settings

Hand-written.

Revision ID: c5d8f1a3b7e9
Revises: f279605c0305
Create Date: 2026-11-24 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = 'c5d8f1a3b7e9'
down_revision: Union[str, None] = 'f279605c0305'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _json():
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _timestamps():
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "salary_advances",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id"), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("given_on", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("recovery_start", sa.String(length=7), nullable=False),
        sa.Column("installment_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("installments", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="ACTIVE"),
        sa.Column("skip_months", _json(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=150), nullable=True),
        sa.Column("closed_on", sa.Date(), nullable=True),
        sa.Column("closed_by", sa.String(length=150), nullable=True),
        sa.Column("close_note", sa.String(length=500), nullable=True),
        *_timestamps(),
    )
    op.create_index("ix_salary_advances_employee_id", "salary_advances", ["employee_id"])
    op.create_index("ix_salary_advances_status", "salary_advances", ["status"])

    op.create_table(
        "final_settlement_settings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("encashable_leave_codes", _json(), nullable=False),
        sa.Column("encashment_basis", sa.String(length=20), nullable=False, server_default="BASIC_DA_26"),
        sa.Column("basic_da_codes", _json(), nullable=False),
        sa.Column("default_notice_days", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("gratuity_cap", sa.Numeric(14, 2), nullable=True),
        sa.Column("updated_by", sa.Integer(), sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        *_timestamps(),
    )

    op.create_table(
        "final_settlements",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id"), nullable=False),
        sa.Column("resignation_date", sa.Date(), nullable=True),
        sa.Column("last_working_day", sa.Date(), nullable=False),
        sa.Column("notice_period_days", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("notice_served_days", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("notice_recovery_waived", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("waiver_reason", sa.String(length=500), nullable=True),
        sa.Column("lop_days", sa.Numeric(6, 2), nullable=True),
        sa.Column("monthly_basic_da_override", sa.Numeric(12, 2), nullable=True),
        sa.Column("monthly_gross_override", sa.Numeric(12, 2), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("lines", _json(), nullable=False),
        sa.Column("basis", _json(), nullable=False),
        sa.Column("warnings", _json(), nullable=False),
        sa.Column("total_earnings", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("total_deductions", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("net_payable", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="DRAFT"),
        sa.Column("calculated_by", sa.String(length=150), nullable=True),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submitted_by", sa.String(length=150), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.String(length=150), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paid_on", sa.Date(), nullable=True),
        sa.Column("payment_reference", sa.String(length=100), nullable=True),
        sa.Column("cancelled_by", sa.String(length=150), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_reason", sa.String(length=500), nullable=True),
        sa.Column("created_by", sa.String(length=150), nullable=True),
        *_timestamps(),
    )
    op.create_index("ix_final_settlements_employee_id", "final_settlements", ["employee_id"])
    op.create_index("ix_final_settlements_status", "final_settlements", ["status"])

    op.create_table(
        "advance_recoveries",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("advance_id", sa.Integer(), sa.ForeignKey("salary_advances.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("payroll_run_id", sa.Integer(), sa.ForeignKey("payroll_runs.id"), nullable=True),
        sa.Column("settlement_id", sa.Integer(), sa.ForeignKey("final_settlements.id"), nullable=True),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("month", sa.String(length=7), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="PROVISIONAL"),
        sa.Column("note", sa.String(length=500), nullable=True),
        *_timestamps(),
    )
    op.create_index("ix_advance_recoveries_advance_id", "advance_recoveries", ["advance_id"])
    op.create_index("ix_advance_recoveries_payroll_run_id", "advance_recoveries", ["payroll_run_id"])
    op.create_index("ix_advance_recoveries_settlement_id", "advance_recoveries", ["settlement_id"])


def downgrade() -> None:
    op.drop_table("advance_recoveries")
    op.drop_table("final_settlements")
    op.drop_table("final_settlement_settings")
    op.drop_table("salary_advances")
