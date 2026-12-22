"""sign-in settings per customer

Hand-written: Microsoft sign-in, email codes and guest accounts are set per
customer on Settings > Sign-in instead of in the server's .env.

Revision ID: c3e8f1a2b4d6
Revises: a7c41e5d9b02
Create Date: 2026-12-22 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c3e8f1a2b4d6"
down_revision: Union[str, None] = "a7c41e5d9b02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sign_in_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("microsoft_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("microsoft_tenant_id", sa.String(length=36), nullable=True),
        sa.Column("microsoft_client_id", sa.String(length=36), nullable=True),
        sa.Column("work_email_domains", sa.String(length=500), nullable=True),
        sa.Column("email_code_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("guest_accounts_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_by", sa.String(length=150), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("sign_in_settings")
