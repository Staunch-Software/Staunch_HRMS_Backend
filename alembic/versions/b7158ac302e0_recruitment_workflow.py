"""Snapshot interview plans and retain scored revisions and confirmed job spend."""
import sqlalchemy as sa
from alembic import op

revision = "b7158ac302e0"
down_revision = "b7158ac302df"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("rec_applications", sa.Column("interview_plan", sa.JSON(), nullable=True))
    op.add_column("rec_interviews", sa.Column("round_number", sa.Integer(), nullable=True))
    op.add_column("rec_interviews", sa.Column("rating_max", sa.Integer(), nullable=True))
    op.add_column("rec_interview_assignments", sa.Column("revisions", sa.Text(), nullable=True))
    op.add_column("rec_publications", sa.Column("confirmed_spend", sa.Numeric(14, 2), nullable=True))
    op.add_column("rec_publications", sa.Column("spend_currency", sa.String(3), nullable=True))


def downgrade():
    op.drop_column("rec_publications", "spend_currency")
    op.drop_column("rec_publications", "confirmed_spend")
    op.drop_column("rec_interview_assignments", "revisions")
    op.drop_column("rec_interviews", "rating_max")
    op.drop_column("rec_interviews", "round_number")
    op.drop_column("rec_applications", "interview_plan")
