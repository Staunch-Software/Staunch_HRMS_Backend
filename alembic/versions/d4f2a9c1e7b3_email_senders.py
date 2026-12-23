"""email sender mailboxes per customer

Hand-written: HR can add extra mailboxes on Settings > Email and send
announcements or one-to-one messages from them.

Revision ID: d4f2a9c1e7b3
Revises: b3d4a1c95672
Create Date: 2026-12-22 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4f2a9c1e7b3"
down_revision: Union[str, None] = "b3d4a1c95672"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "email_senders",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("address", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=150), nullable=False),
        sa.Column("use_for_direct", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["admin_users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("address"),
    )
    op.add_column("email_messages", sa.Column("sender_address", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("email_messages", "sender_address")
    op.drop_table("email_senders")
