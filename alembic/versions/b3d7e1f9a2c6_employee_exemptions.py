"""employee exemptions: attendance, payroll and approvals

Adds employees.attendance_exempt, payroll_exempt and approval_exempt (all
false for existing rows). Hand-written.

Revision ID: b3d7e1f9a2c6
Revises: 8ac472f79bfd
Create Date: 2026-11-24 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b3d7e1f9a2c6'
down_revision: Union[str, None] = '8ac472f79bfd'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = ("attendance_exempt", "payroll_exempt", "approval_exempt")


def upgrade() -> None:
    for name in COLUMNS:
        op.add_column("employees", sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    for name in reversed(COLUMNS):
        op.drop_column("employees", name)
