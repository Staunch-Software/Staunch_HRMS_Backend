"""merge customer integrations and appointment letter

Revision ID: 0bcc89d7bab7
Revises: e3b8a1c6d2f9, f3b7c8d91e42
Create Date: 2026-12-21 13:07:55.394167

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0bcc89d7bab7'
down_revision: Union[str, None] = ('e3b8a1c6d2f9', 'f3b7c8d91e42')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
