"""Host name kinds: "app" (HR app and employee portal) or "careers" (the
candidate portal, which reaches only the public API).

Revision ID: c0a4_domain_kind
Revises: c0a3_console
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op

revision = "c0a4_domain_kind"
down_revision = "c0a3_console"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tenant_domains") as batch:
        batch.add_column(sa.Column("kind", sa.String(length=20), nullable=False, server_default="app"))


def downgrade() -> None:
    with op.batch_alter_table("tenant_domains") as batch:
        batch.drop_column("kind")
