"""email message sender address

Revision ID: b3d9f1a6c2e8
Revises: a7c41e5d9b02
Create Date: 2026-12-18 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b3d9f1a6c2e8'
down_revision: Union[str, None] = 'a7c41e5d9b02'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('email_messages', sa.Column('sender_address', sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column('email_messages', 'sender_address')
