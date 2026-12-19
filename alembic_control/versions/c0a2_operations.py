"""Operations: schema revision, provisioning progress, deletion request, job runs.

Revision ID: c0a2_operations
Revises: c0a1_control_initial
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op

revision = "c0a2_operations"
down_revision = "c0a1_control_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tenants") as batch:
        batch.add_column(sa.Column("schema_revision", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("provision_step", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("last_error", sa.Text(), nullable=True))
        batch.add_column(sa.Column("deletion_requested_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "job_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_slug", sa.String(length=30), nullable=False),
        sa.Column("job", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
    )
    op.create_index("ix_job_runs_tenant_slug", "job_runs", ["tenant_slug"])


def downgrade() -> None:
    op.drop_index("ix_job_runs_tenant_slug", table_name="job_runs")
    op.drop_table("job_runs")
    with op.batch_alter_table("tenants") as batch:
        batch.drop_column("deletion_requested_at")
        batch.drop_column("last_error")
        batch.drop_column("provision_step")
        batch.drop_column("schema_revision")
