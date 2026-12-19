"""Provider console: plans, modules, verified domains, staff logins, audit,
support access and release runs.

Revision ID: c0a3_console
Revises: c0a2_operations
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op

revision = "c0a3_console"
down_revision = "c0a2_operations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tenants") as batch:
        batch.add_column(sa.Column("plan", sa.String(length=40), nullable=False, server_default="standard"))
        batch.add_column(sa.Column("first_login_username", sa.String(length=150), nullable=True))
        batch.add_column(sa.Column("first_login_sealed", sa.Text(), nullable=True))
    with op.batch_alter_table("tenant_domains") as batch:
        batch.add_column(sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True))
    # Every host name registered so far was added by Staunch: trusted.
    op.execute("UPDATE tenant_domains SET verified_at = created_at")

    op.create_table(
        "tenant_modules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("module", sa.String(length=40), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("tenant_id", "module", name="uq_tenant_modules_module"),
    )
    op.create_index("ix_tenant_modules_tenant_id", "tenant_modules", ["tenant_id"])

    op.create_table(
        "provider_users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("username", sa.String(length=150), nullable=False, unique=True),
        sa.Column("display_name", sa.String(length=150), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("hashed_password", sa.String(length=255), nullable=False),
        sa.Column("must_change_password", sa.Boolean(), nullable=False),
        sa.Column("totp_secret_sealed", sa.Text(), nullable=True),
        sa.Column("totp_enabled", sa.Boolean(), nullable=False),
        sa.Column("totp_last_step", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("failed_login_count", sa.Integer(), nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("token_version", sa.Integer(), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "provider_audit",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(length=150), nullable=False),
        sa.Column("action", sa.String(length=60), nullable=False),
        sa.Column("tenant_slug", sa.String(length=30), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
    )
    op.create_index("ix_provider_audit_at", "provider_audit", ["at"])
    op.create_index("ix_provider_audit_tenant_slug", "provider_audit", ["tenant_slug"])

    op.create_table(
        "support_access",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("staff_username", sa.String(length=150), nullable=False),
        sa.Column("staff_name", sa.String(length=150), nullable=False),
        sa.Column("tenant_slug", sa.String(length=30), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("allow_changes", sa.Boolean(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.String(length=150), nullable=True),
    )
    op.create_index("ix_support_access_staff_username", "support_access", ["staff_username"])
    op.create_index("ix_support_access_tenant_slug", "support_access", ["tenant_slug"])

    op.create_table(
        "release_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("started_by", sa.String(length=150), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("canary", sa.String(length=30), nullable=True),
        sa.Column("target_revision", sa.String(length=64), nullable=True),
        sa.Column("results", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("release_runs")
    op.drop_index("ix_support_access_tenant_slug", table_name="support_access")
    op.drop_index("ix_support_access_staff_username", table_name="support_access")
    op.drop_table("support_access")
    op.drop_index("ix_provider_audit_tenant_slug", table_name="provider_audit")
    op.drop_index("ix_provider_audit_at", table_name="provider_audit")
    op.drop_table("provider_audit")
    op.drop_table("provider_users")
    op.drop_index("ix_tenant_modules_tenant_id", table_name="tenant_modules")
    op.drop_table("tenant_modules")
    with op.batch_alter_table("tenant_domains") as batch:
        batch.drop_column("verified_at")
    with op.batch_alter_table("tenants") as batch:
        batch.drop_column("first_login_sealed")
        batch.drop_column("first_login_username")
        batch.drop_column("plan")
