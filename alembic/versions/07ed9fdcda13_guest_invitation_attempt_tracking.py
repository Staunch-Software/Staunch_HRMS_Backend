"""guest invitation attempt tracking

Revision ID: 07ed9fdcda13
Revises: cbee3a2b7bae
Create Date: 2026-12-16 16:28:59.821983

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '07ed9fdcda13'
down_revision: Union[str, None] = 'cbee3a2b7bae'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('microsoft_guest_invitations', sa.Column('attempt_state', sa.String(length=20), server_default='Succeeded', nullable=False))
    op.add_column('microsoft_guest_invitations', sa.Column('attempt_version', sa.Integer(), server_default='0', nullable=False))
    op.add_column('microsoft_guest_invitations', sa.Column('attempt_started_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('microsoft_guest_invitations', sa.Column('last_error_code', sa.String(length=100), nullable=True))

    # Backfill without touching any identity mapping (guest_object_id,
    # invitation_id, status, employee/user links are left as they are).
    # A pre-existing 'Creating' row was written by an attempt whose outcome can
    # no longer be known, so it becomes 'Unknown', never 'Creating'. This also
    # guarantees the partial unique index below cannot fail on legacy data.
    op.execute(
        """
        UPDATE microsoft_guest_invitations
        SET attempt_started_at = invited_at,
            attempt_state = CASE status
                WHEN 'Creating' THEN 'Unknown'
                WHEN 'Failed' THEN 'Failed'
                ELSE 'Succeeded'
            END
        """
    )

    op.create_index('uq_microsoft_guest_one_inflight_per_employee', 'microsoft_guest_invitations', ['employee_id'], unique=True, postgresql_where=sa.text("attempt_state = 'Creating'"), sqlite_where=sa.text("attempt_state = 'Creating'"))


def downgrade() -> None:
    op.drop_index('uq_microsoft_guest_one_inflight_per_employee', table_name='microsoft_guest_invitations', postgresql_where=sa.text("attempt_state = 'Creating'"), sqlite_where=sa.text("attempt_state = 'Creating'"))
    op.drop_column('microsoft_guest_invitations', 'last_error_code')
    op.drop_column('microsoft_guest_invitations', 'attempt_started_at')
    op.drop_column('microsoft_guest_invitations', 'attempt_version')
    op.drop_column('microsoft_guest_invitations', 'attempt_state')
