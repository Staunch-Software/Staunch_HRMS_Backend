"""employee pay setup pending

Adds employees.pay_setup_pending: set when Recruitment creates an employee
from a joining record, cleared once HR saves their pay profile or salary
structure. Payroll runs leave these employees out until then.
Hand-written.

Revision ID: b7158ac302e2
Revises: b7158ac302e1
Create Date: 2026-12-19 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7158ac302e2'
down_revision: Union[str, None] = 'b7158ac302e1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("employees", sa.Column("pay_setup_pending", sa.Boolean(), nullable=False,
                                         server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("employees", "pay_setup_pending")
