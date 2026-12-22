"""bank account change requests

Hand-written: adds the bank_change_requests table (employee request, HR
decision, encrypted requested account number and previous-details snapshot,
encrypted proof document). Adds one table only; employee_bank_accounts is
unchanged.

Revision ID: b8c4d2e6f1a3
Revises: d7a1c3e5f902
Create Date: 2026-12-17 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "b8c4d2e6f1a3"
down_revision: Union[str, None] = "d7a1c3e5f902"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PENDING = "status = 'PENDING_HR'"


def _json():
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _ts(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "bank_change_requests",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("request_no", sa.String(length=30), nullable=False),
        sa.Column("employee_id", sa.Integer(), nullable=False),
        sa.Column("bank_account_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=15), nullable=False),
        sa.Column("old_bank_details_snapshot", _json(), nullable=True),
        sa.Column("new_account_holder_name", sa.String(length=150), nullable=False),
        sa.Column("new_bank_name", sa.String(length=150), nullable=False),
        sa.Column("new_account_number", sa.Text(), nullable=False),
        sa.Column("new_ifsc_code", sa.String(length=11), nullable=False),
        sa.Column("new_branch_name", sa.String(length=150), nullable=False),
        sa.Column("proof_document_type", sa.String(length=20), nullable=False),
        sa.Column("proof_document_name", sa.String(length=200), nullable=False),
        sa.Column("proof_document_content_type", sa.String(length=100), nullable=False),
        sa.Column("proof_document_size", sa.Integer(), nullable=False),
        sa.Column("proof_document_data", sa.LargeBinary(), nullable=True),
        sa.Column("employee_remarks", sa.Text(), nullable=True),
        sa.Column("hr_remarks", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.Integer(), nullable=True),
        _ts("submitted_at"),
        _ts("reviewed_at", True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["bank_account_id"], ["employee_bank_accounts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["admin_users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_bank_change_requests_request_no", "bank_change_requests", ["request_no"], unique=True)
    op.create_index("ix_bank_change_requests_employee_id", "bank_change_requests", ["employee_id"])
    op.create_index("ix_bank_change_requests_status", "bank_change_requests", ["status"])
    op.create_index(
        "ix_bank_change_requests_status_submitted", "bank_change_requests", ["status", "submitted_at"]
    )
    op.create_index(
        "uq_bank_change_requests_one_pending", "bank_change_requests", ["employee_id"], unique=True,
        postgresql_where=sa.text(PENDING), sqlite_where=sa.text(PENDING),
    )


def downgrade() -> None:
    op.drop_index("uq_bank_change_requests_one_pending", table_name="bank_change_requests")
    op.drop_index("ix_bank_change_requests_status_submitted", table_name="bank_change_requests")
    op.drop_index("ix_bank_change_requests_status", table_name="bank_change_requests")
    op.drop_index("ix_bank_change_requests_employee_id", table_name="bank_change_requests")
    op.drop_index("ix_bank_change_requests_request_no", table_name="bank_change_requests")
    op.drop_table("bank_change_requests")
