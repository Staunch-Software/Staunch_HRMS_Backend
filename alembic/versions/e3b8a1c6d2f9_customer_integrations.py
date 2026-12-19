"""customer integrations

Adds bank_integrations (ICICI), attendance_integrations (Matrix COSEC) and
outlook_integrations (Microsoft 365 OAuth2): per-customer settings that
replace the matching .env values while enabled. Hand-written.

Revision ID: e3b8a1c6d2f9
Revises: b7158ac302e2
Create Date: 2026-12-19 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e3b8a1c6d2f9'
down_revision: Union[str, None] = 'b7158ac302e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _timestamps() -> list:
    return [
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        'bank_integrations',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('api_key', sa.Text(), nullable=True),
        sa.Column('corp_id', sa.String(length=100), nullable=True),
        sa.Column('user_id', sa.String(length=100), nullable=True),
        sa.Column('aggr_id', sa.String(length=100), nullable=True),
        sa.Column('aggr_name', sa.String(length=200), nullable=True),
        sa.Column('urn', sa.String(length=200), nullable=True),
        sa.Column('base_url', sa.String(length=300), nullable=True),
        sa.Column('encryption_enabled', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('bank_certificate_pem', sa.Text(), nullable=True),
        sa.Column('client_certificate_pem', sa.Text(), nullable=True),
        sa.Column('client_private_key_pem', sa.Text(), nullable=True),
        sa.Column('callback_token', sa.Text(), nullable=True),
        sa.Column('callback_allowed_ips', sa.String(length=500), nullable=True),
        sa.Column('updated_by', sa.String(length=150), nullable=True),
        *_timestamps(),
    )
    op.create_table(
        'attendance_integrations',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('base_url', sa.String(length=300), nullable=True),
        sa.Column('username', sa.String(length=150), nullable=True),
        sa.Column('password', sa.Text(), nullable=True),
        sa.Column('timeout_seconds', sa.Float(), nullable=False, server_default='30'),
        sa.Column('updated_by', sa.String(length=150), nullable=True),
        *_timestamps(),
    )
    op.create_table(
        'outlook_integrations',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('directory_id', sa.String(length=100), nullable=True),
        sa.Column('client_id', sa.String(length=100), nullable=True),
        sa.Column('client_secret', sa.Text(), nullable=True),
        sa.Column('updated_by', sa.String(length=150), nullable=True),
        *_timestamps(),
    )


def downgrade() -> None:
    op.drop_table('outlook_integrations')
    op.drop_table('attendance_integrations')
    op.drop_table('bank_integrations')
