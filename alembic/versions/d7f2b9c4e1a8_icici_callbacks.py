"""icici callbacks

Adds icici_callbacks: every packet ICICI posts to the payment callback URL,
with the matched disbursement batch and the outcome it reports.
Hand-written.

Revision ID: d7f2b9c4e1a8
Revises: c5a8e2d4f1b7
Create Date: 2026-12-07 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd7f2b9c4e1a8'
down_revision: Union[str, None] = 'c5a8e2d4f1b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "icici_callbacks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_ip", sa.String(64), nullable=True),
        sa.Column("encrypted", sa.Boolean(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("reference", sa.String(100), nullable=True),
        sa.Column("status_text", sa.String(255), nullable=True),
        sa.Column("disbursement_batch_id", sa.Integer(), sa.ForeignKey("disbursement_batches.id"), nullable=True),
        sa.Column("payload", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_icici_callbacks_received_at", "icici_callbacks", ["received_at"])
    op.create_index("ix_icici_callbacks_reference", "icici_callbacks", ["reference"])
    op.create_index("ix_icici_callbacks_disbursement_batch_id", "icici_callbacks", ["disbursement_batch_id"])


def downgrade() -> None:
    op.drop_index("ix_icici_callbacks_disbursement_batch_id", table_name="icici_callbacks")
    op.drop_index("ix_icici_callbacks_reference", table_name="icici_callbacks")
    op.drop_index("ix_icici_callbacks_received_at", table_name="icici_callbacks")
    op.drop_table("icici_callbacks")
