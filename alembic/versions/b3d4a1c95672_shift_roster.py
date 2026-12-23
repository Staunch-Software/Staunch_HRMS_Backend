"""Shift definitions and employee rosters for the attendance module."""
from alembic import op
import sqlalchemy as sa

revision = "b3d4a1c95672"
down_revision = "c3e8f1a2b4d6"
branch_labels = None
depends_on = None


def _timestamps():
    return (
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def upgrade():
    op.create_table(
        "shift_definitions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("name_key", sa.String(240), nullable=False, unique=True),
        sa.Column("start_time", sa.Time, nullable=False),
        sa.Column("end_time", sa.Time, nullable=False),
        sa.Column("color", sa.String(7), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("start_time <> end_time", name="ck_shift_times"),
    )
    op.create_table(
        "shift_assignments",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("shift_id", sa.Integer, sa.ForeignKey("shift_definitions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("work_date", sa.Date, nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("employee_id", "work_date", name="uq_shift_employee_date"),
    )
    op.create_index("ix_shift_work_date", "shift_assignments", ["work_date"])
    op.create_index("ix_shift_definition", "shift_assignments", ["shift_id"])


def downgrade():
    op.drop_table("shift_assignments")
    op.drop_table("shift_definitions")
