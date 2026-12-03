"""opening salary and TDS on the tax declaration

Adds employee_tax_declarations.opening_gross, opening_tds and
opening_through: salary and TDS of the financial year paid before this
system was used, up to and including the month of opening_through.
Hand-written.

Revision ID: c5a8e2d4f1b7
Revises: b3d7e1f9a2c6
Create Date: 2026-12-03 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c5a8e2d4f1b7'
down_revision: Union[str, None] = 'b3d7e1f9a2c6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("employee_tax_declarations", sa.Column("opening_gross", sa.Numeric(12, 2), nullable=True))
    op.add_column("employee_tax_declarations", sa.Column("opening_tds", sa.Numeric(12, 2), nullable=True))
    op.add_column("employee_tax_declarations", sa.Column("opening_through", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("employee_tax_declarations", "opening_through")
    op.drop_column("employee_tax_declarations", "opening_tds")
    op.drop_column("employee_tax_declarations", "opening_gross")
