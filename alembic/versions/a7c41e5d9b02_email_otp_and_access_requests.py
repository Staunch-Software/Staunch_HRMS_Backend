"""email otp and access requests

Revision ID: a7c41e5d9b02
Revises: 07ed9fdcda13
Create Date: 2026-12-17 12:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7c41e5d9b02'
down_revision: Union[str, None] = '07ed9fdcda13'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'email_otps',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('email', sa.String(length=254), nullable=False),
        sa.Column('otp_hash', sa.String(length=64), nullable=False),
        sa.Column('ip_hash', sa.String(length=64), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_email_otps_email_created', 'email_otps', ['email', 'created_at'])
    op.create_index('ix_email_otps_ip_created', 'email_otps', ['ip_hash', 'created_at'])

    op.create_table(
        'access_requests',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('email', sa.String(length=254), nullable=False),
        sa.Column('auth_method', sa.String(length=20), nullable=False),
        sa.Column('employee_id', sa.Integer(), nullable=True),
        sa.Column('microsoft_tenant_id', sa.String(length=36), nullable=True),
        sa.Column('microsoft_object_id', sa.String(length=36), nullable=True),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('decided_by', sa.Integer(), nullable=True),
        sa.Column('decided_by_username', sa.String(length=150), nullable=True),
        sa.Column('decision_reason', sa.Text(), nullable=True),
        sa.Column('last_requested_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['decided_by'], ['admin_users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['employee_id'], ['employees.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email', 'auth_method', name='uq_access_requests_email_method'),
    )
    op.create_index('ix_access_requests_email', 'access_requests', ['email'])
    op.create_index('ix_access_requests_employee_id', 'access_requests', ['employee_id'])
    op.create_index('ix_access_requests_status', 'access_requests', ['status'])


def downgrade() -> None:
    op.drop_index('ix_access_requests_status', table_name='access_requests')
    op.drop_index('ix_access_requests_employee_id', table_name='access_requests')
    op.drop_index('ix_access_requests_email', table_name='access_requests')
    op.drop_table('access_requests')
    op.drop_index('ix_email_otps_ip_created', table_name='email_otps')
    op.drop_index('ix_email_otps_email_created', table_name='email_otps')
    op.drop_table('email_otps')
