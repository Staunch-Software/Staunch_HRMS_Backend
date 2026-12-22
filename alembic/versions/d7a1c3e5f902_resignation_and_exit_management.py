"""resignation and exit management

Hand-written: resignation requests with their sequential manager / HR
approval, the exit checklist, relieving and experience letters with their
own approval history, and a workflow history. Adds tables only.

Revision ID: d7a1c3e5f902
Revises: 0bcc89d7bab7
Create Date: 2026-12-16 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "d7a1c3e5f902"
down_revision: Union[str, None] = "0bcc89d7bab7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OPEN_STATUSES = "status IN ('PENDING_MANAGER', 'PENDING_HR', 'HR_APPROVED')"


def _json():
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _ts(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _user_fk(name: str) -> sa.Column:
    return sa.Column(name, sa.Integer(), sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)


def upgrade() -> None:
    op.create_table(
        "resignation_requests",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("request_no", sa.String(length=30), nullable=False),
        sa.Column("employee_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=25), nullable=False),
        sa.Column("resignation_date", sa.Date(), nullable=False),
        sa.Column("proposed_last_working_day", sa.Date(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("comments", sa.Text(), nullable=True),
        sa.Column("manager_id", sa.Integer(), nullable=True),
        sa.Column("manager_status", sa.String(length=10), nullable=False),
        _user_fk("manager_action_by"),
        _ts("manager_action_at", True),
        sa.Column("manager_remarks", sa.Text(), nullable=True),
        sa.Column("hr_status", sa.String(length=10), nullable=False),
        _user_fk("hr_action_by"),
        _ts("hr_action_at", True),
        sa.Column("hr_remarks", sa.Text(), nullable=True),
        sa.Column("confirmed_last_working_day", sa.Date(), nullable=True),
        sa.Column("notice_period_days", sa.Integer(), nullable=True),
        sa.Column("notice_start_date", sa.Date(), nullable=True),
        sa.Column("notice_end_date", sa.Date(), nullable=True),
        _ts("withdrawn_at", True),
        sa.Column("withdrawn_reason", sa.Text(), nullable=True),
        _user_fk("exit_completed_by"),
        _ts("exit_completed_at", True),
        sa.Column("exit_remarks", sa.Text(), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["manager_id"], ["employees.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_resignation_requests_request_no", "resignation_requests", ["request_no"], unique=True)
    op.create_index("ix_resignation_requests_employee_id", "resignation_requests", ["employee_id"])
    op.create_index("ix_resignation_requests_status", "resignation_requests", ["status"])
    op.create_index("ix_resignation_requests_manager_id", "resignation_requests", ["manager_id"])
    op.create_index("ix_resignation_requests_status_created", "resignation_requests", ["status", "created_at"])
    op.create_index(
        "uq_resignation_requests_one_open", "resignation_requests", ["employee_id"], unique=True,
        postgresql_where=sa.text(OPEN_STATUSES), sqlite_where=sa.text(OPEN_STATUSES),
    )

    op.create_table(
        "resignation_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("resignation_id", sa.Integer(), nullable=False),
        sa.Column("event", sa.String(length=40), nullable=False),
        sa.Column("from_status", sa.String(length=25), nullable=True),
        sa.Column("to_status", sa.String(length=25), nullable=True),
        _user_fk("actor_user_id"),
        sa.Column("actor_name", sa.String(length=200), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        _ts("created_at"),
        sa.ForeignKeyConstraint(["resignation_id"], ["resignation_requests.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_resignation_events_resignation_id", "resignation_events", ["resignation_id"])

    op.create_table(
        "resignation_exit_items",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("resignation_id", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(length=10), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("responsible_employee_id", sa.Integer(), nullable=True),
        sa.Column("responsible_name", sa.String(length=150), nullable=True),
        sa.Column("status", sa.String(length=10), nullable=False),
        _user_fk("completed_by"),
        _ts("completed_at", True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        _ts("created_at"),
        _ts("updated_at"),
        sa.ForeignKeyConstraint(["resignation_id"], ["resignation_requests.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["responsible_employee_id"], ["employees.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_resignation_exit_items_resignation_id", "resignation_exit_items", ["resignation_id"])

    op.create_table(
        "resignation_documents",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("resignation_id", sa.Integer(), nullable=False),
        sa.Column("doc_type", sa.String(length=12), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=25), nullable=False),
        sa.Column("reference_no", sa.String(length=40), nullable=False),
        sa.Column("fields", _json(), nullable=False),
        sa.Column("pdf_data", sa.LargeBinary(), nullable=True),
        _user_fk("generated_by"),
        _ts("generated_at", True),
        _ts("sent_at", True),
        _user_fk("manager_action_by"),
        _ts("manager_action_at", True),
        sa.Column("manager_remarks", sa.Text(), nullable=True),
        _user_fk("hr_action_by"),
        _ts("hr_action_at", True),
        sa.Column("hr_remarks", sa.Text(), nullable=True),
        _ts("published_at", True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.ForeignKeyConstraint(["resignation_id"], ["resignation_requests.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("resignation_id", "doc_type", "version", name="uq_resignation_documents_version"),
    )
    op.create_index("ix_resignation_documents_resignation_id", "resignation_documents", ["resignation_id"])
    op.create_index("ix_resignation_documents_status", "resignation_documents", ["status"])

    op.create_table(
        "resignation_document_approvals",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("document_id", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(length=10), nullable=False),
        sa.Column("action", sa.String(length=20), nullable=False),
        _user_fk("actor_user_id"),
        sa.Column("actor_employee_id", sa.Integer(), nullable=True),
        sa.Column("actor_name", sa.String(length=200), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        _ts("created_at"),
        sa.ForeignKeyConstraint(["document_id"], ["resignation_documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_employee_id"], ["employees.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_resignation_document_approvals_document_id", "resignation_document_approvals", ["document_id"])


def downgrade() -> None:
    op.drop_table("resignation_document_approvals")
    op.drop_table("resignation_documents")
    op.drop_table("resignation_exit_items")
    op.drop_table("resignation_events")
    op.drop_table("resignation_requests")
