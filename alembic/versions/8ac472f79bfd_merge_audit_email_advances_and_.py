"""merge audit, email, advances and settlement heads

Revision ID: 8ac472f79bfd
Revises: a7c3e9f1b2d4, a7c4e9d2b1f3, c5d8f1a3b7e9
Create Date: 2026-11-24 10:04:02.919909

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8ac472f79bfd'
down_revision: Union[str, None] = ('a7c3e9f1b2d4', 'a7c4e9d2b1f3', 'c5d8f1a3b7e9')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
