"""activity history (audit_logs) and login security columns

Creates audit_logs and adds admin_users.failed_login_count, locked_until,
token_version and password_changed_at. Hand-written.

Revision ID: a7c4e9d2b1f3
Revises: f279605c0305
Create Date: 2026-11-23 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'a7c4e9d2b1f3'
down_revision: Union[str, None] = 'f279605c0305'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _json():
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("admin_users", sa.Column("failed_login_count", sa.Integer(), nullable=False,
                                           server_default=sa.text("0")))
    op.add_column("admin_users", sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("admin_users", sa.Column("token_version", sa.Integer(), nullable=False,
                                           server_default=sa.text("0")))
    op.add_column("admin_users", sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("admin_users.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("actor_username", sa.String(length=150), nullable=True),
        sa.Column("action", sa.String(length=60), nullable=False),
        sa.Column("entity_type", sa.String(length=40), nullable=False),
        sa.Column("entity_id", sa.String(length=40), nullable=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id", ondelete="SET NULL"), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("details", _json(), nullable=True),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
    )
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"])
    op.create_index("ix_audit_logs_employee_created", "audit_logs", ["employee_id", "created_at"])
    op.create_index("ix_audit_logs_action", "audit_logs", ["action"])


def downgrade() -> None:
    op.drop_index("ix_audit_logs_action", table_name="audit_logs")
    op.drop_index("ix_audit_logs_employee_created", table_name="audit_logs")
    op.drop_index("ix_audit_logs_created_at", table_name="audit_logs")
    op.drop_table("audit_logs")
    op.drop_column("admin_users", "password_changed_at")
    op.drop_column("admin_users", "token_version")
    op.drop_column("admin_users", "locked_until")
    op.drop_column("admin_users", "failed_login_count")
