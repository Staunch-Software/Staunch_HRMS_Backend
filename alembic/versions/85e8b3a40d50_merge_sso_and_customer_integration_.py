"""merge SSO and customer integration migrations

Revision ID: 85e8b3a40d50
Revises: b3d9f1a6c2e8, e3b8a1c6d2f9
Create Date: 2026-12-21 12:17:33.382457

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '85e8b3a40d50'
down_revision: Union[str, None] = ('b3d9f1a6c2e8', 'e3b8a1c6d2f9')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
