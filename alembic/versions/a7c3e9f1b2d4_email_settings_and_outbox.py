"""email settings and outbox

Hand-written: singleton email_settings (SMTP, encrypted password, event
toggles, daily email bookkeeping) and the email_messages outbox.

Revision ID: a7c3e9f1b2d4
Revises: f279605c0305
Create Date: 2026-11-23 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7c3e9f1b2d4"
down_revision: Union[str, None] = "f279605c0305"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "email_settings",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("host", sa.String(length=200), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("security", sa.String(length=10), nullable=False),
        sa.Column("username", sa.String(length=255), nullable=True),
        sa.Column("password", sa.Text(), nullable=True),
        sa.Column("from_address", sa.String(length=255), nullable=True),
        sa.Column("from_name", sa.String(length=150), nullable=True),
        sa.Column("reply_to", sa.String(length=255), nullable=True),
        sa.Column("notify_request_submitted", sa.Boolean(), nullable=False),
        sa.Column("notify_request_decided", sa.Boolean(), nullable=False),
        sa.Column("payslip_on_release", sa.Boolean(), nullable=False),
        sa.Column("manager_daily_reminder", sa.Boolean(), nullable=False),
        sa.Column("reminder_time", sa.String(length=5), nullable=False),
        sa.Column("hr_daily_summary", sa.Boolean(), nullable=False),
        sa.Column("last_manager_reminder_on", sa.Date(), nullable=True),
        sa.Column("last_hr_summary_on", sa.Date(), nullable=True),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["updated_by"], ["admin_users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "email_messages",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("to_address", sa.String(length=255), nullable=False),
        sa.Column("cc", sa.String(length=500), nullable=True),
        sa.Column("subject", sa.String(length=300), nullable=False),
        sa.Column("html", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("attachment_filename", sa.String(length=200), nullable=True),
        sa.Column("attachment_data", sa.LargeBinary(), nullable=True),
        sa.Column("attachment_ref", sa.String(length=100), nullable=True),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("category", sa.String(length=40), nullable=True),
        sa.Column("related_type", sa.String(length=40), nullable=True),
        sa.Column("related_id", sa.String(length=40), nullable=True),
        sa.Column("employee_id", sa.Integer(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["created_by"], ["admin_users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_email_messages_status_id", "email_messages", ["status", "id"])
    op.create_index("ix_email_messages_related", "email_messages", ["related_type", "related_id"])
    op.create_index("ix_email_messages_employee_id", "email_messages", ["employee_id"])


def downgrade() -> None:
    op.drop_index("ix_email_messages_employee_id", table_name="email_messages")
    op.drop_index("ix_email_messages_related", table_name="email_messages")
    op.drop_index("ix_email_messages_status_id", table_name="email_messages")
    op.drop_table("email_messages")
    op.drop_table("email_settings")
