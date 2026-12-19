"""Recruitment applications, interviews, publication, offers and joining."""
from alembic import op
import sqlalchemy as sa

revision = "b7158ac302df"
down_revision = "b7158ac302de"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("uq_rec_opening_identity", "rec_openings", ["tenant_id", "id"], unique=True)
    op.create_table('rec_rate_limits',
    sa.Column('key', sa.String(), nullable=False),
    sa.Column('started', sa.DateTime(timezone=True), nullable=False),
    sa.Column('count', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_table('rec_candidates',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('email', sa.Text(), nullable=True),
    sa.Column('mobile', sa.Text(), nullable=True),
    sa.Column('email_key', sa.String(length=64), nullable=True),
    sa.Column('mobile_key', sa.String(length=64), nullable=True),
    sa.Column('details', sa.Text(), nullable=False),
    sa.Column('hold', sa.Boolean(), nullable=False),
    sa.Column('erased', sa.Boolean(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'email_key'),
    sa.UniqueConstraint('tenant_id', 'id'),
    sa.UniqueConstraint('tenant_id', 'mobile_key')
    )
    op.create_index(op.f('ix_rec_candidates_tenant_id'), 'rec_candidates', ['tenant_id'], unique=False)
    op.create_table('rec_events',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('actor_id', sa.Integer(), nullable=True),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('object_id', sa.Integer(), nullable=False),
    sa.Column('action', sa.String(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('event_key', sa.String(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['actor_id'], ['admin_users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('event_key')
    )
    op.create_index('ix_rec_activity', 'rec_events', ['tenant_id', 'kind', 'object_id'], unique=False)
    op.create_table('rec_import_batches',
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('rows', sa.Text(), nullable=False),
    sa.Column('result', sa.JSON(), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['admin_users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('rec_settings',
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('domain', sa.String(length=253), nullable=True),
    sa.Column('domain_nonce', sa.String(), nullable=True),
    sa.Column('verified_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('config', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.PrimaryKeyConstraint('tenant_id'),
    sa.UniqueConstraint('domain')
    )
    op.create_table('rec_dispatches',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('payload', sa.Text(), nullable=False),
    sa.Column('candidate_id', sa.Integer(), nullable=True),
    sa.Column('deadline', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['candidate_id'], ['rec_candidates.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('rec_applications',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('candidate_id', sa.Integer(), nullable=False),
    sa.Column('opening_id', sa.Integer(), nullable=False),
    sa.Column('stage', sa.String(), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=False),
    sa.Column('first_source', sa.String(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('pipeline', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['tenant_id', 'candidate_id'], ['rec_candidates.tenant_id', 'rec_candidates.id'], ),
    sa.ForeignKeyConstraint(['tenant_id', 'opening_id'], ['rec_openings.tenant_id', 'rec_openings.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_rec_pipeline', 'rec_applications', ['tenant_id', 'opening_id', 'stage'], unique=False)
    op.create_index('uq_rec_active_application', 'rec_applications', ['tenant_id', 'candidate_id', 'opening_id'], unique=True, postgresql_where=sa.text('active'), sqlite_where=sa.text('active = 1'))
    op.create_table('rec_channel_postings',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('opening_id', sa.Integer(), nullable=False),
    sa.Column('channel', sa.String(length=30), nullable=False),
    sa.Column('tracking_key', sa.String(length=64), nullable=False),
    sa.Column('desired', sa.String(), nullable=False),
    sa.Column('confirmed', sa.String(), nullable=False),
    sa.Column('external_url', sa.String(), nullable=True),
    sa.Column('external_id', sa.String(), nullable=True),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['opening_id'], ['rec_openings.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('opening_id', 'channel'),
    sa.UniqueConstraint('tracking_key')
    )
    op.create_index(op.f('ix_rec_channel_postings_opening_id'), 'rec_channel_postings', ['opening_id'], unique=False)
    op.create_table('rec_publications',
    sa.Column('opening_id', sa.Integer(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('approved_version', sa.Integer(), nullable=True),
    sa.Column('pending_version', sa.Integer(), nullable=True),
    sa.Column('maker_id', sa.Integer(), nullable=False),
    sa.Column('approver_id', sa.Integer(), nullable=True),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['approver_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['maker_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['opening_id'], ['rec_openings.id'], ),
    sa.PrimaryKeyConstraint('opening_id')
    )
    op.create_table('rec_application_forms',
    sa.Column('opening_id', sa.Integer(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('questions', sa.JSON(), nullable=False),
    sa.Column('decision', sa.String(), nullable=True),
    sa.Column('reason', sa.String(), nullable=True),
    sa.Column('decided_by', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['decided_by'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['opening_id', 'version'], ['rec_opening_versions.opening_id', 'rec_opening_versions.version'], ),
    sa.PrimaryKeyConstraint('opening_id', 'version')
    )
    op.create_table('rec_board_operations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('opening_id', sa.Integer(), nullable=False),
    sa.Column('posting_id', sa.Integer(), nullable=False),
    sa.Column('operation_key', sa.String(), nullable=False),
    sa.Column('channel', sa.String(), nullable=False),
    sa.Column('account', sa.Text(), nullable=False),
    sa.Column('authorized_by', sa.Integer(), nullable=True),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('action', sa.String(), nullable=False),
    sa.Column('state', sa.String(), nullable=False),
    sa.Column('next_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('lease', sa.String(), nullable=True),
    sa.Column('error', sa.String(), nullable=True),
    sa.Column('correlation', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['authorized_by'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['opening_id'], ['rec_openings.id'], ),
    sa.ForeignKeyConstraint(['posting_id'], ['rec_channel_postings.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('operation_key')
    )
    op.create_index(op.f('ix_rec_board_operations_next_at'), 'rec_board_operations', ['next_at'], unique=False)
    op.create_index(op.f('ix_rec_board_operations_posting_id'), 'rec_board_operations', ['posting_id'], unique=False)
    op.create_index(op.f('ix_rec_board_operations_tenant_id'), 'rec_board_operations', ['tenant_id'], unique=False)
    op.create_table('rec_interviews',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('application_id', sa.Integer(), nullable=False),
    sa.Column('starts_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ends_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('zone', sa.String(), nullable=False),
    sa.Column('mode', sa.String(), nullable=False),
    sa.Column('location', sa.Text(), nullable=False),
    sa.Column('title', sa.String(), nullable=False),
    sa.Column('criteria', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['application_id'], ['rec_applications.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_rec_interviews_application_id'), 'rec_interviews', ['application_id'], unique=False)
    op.create_index(op.f('ix_rec_interviews_starts_at'), 'rec_interviews', ['starts_at'], unique=False)
    op.create_table('rec_offers',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('application_id', sa.Integer(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('maker_id', sa.Integer(), nullable=False),
    sa.Column('approver_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('pay_group_id', sa.Integer(), nullable=False),
    sa.Column('annual_ctc', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('joining_date', sa.Date(), nullable=False),
    sa.Column('expires_on', sa.Date(), nullable=False),
    sa.Column('snapshot', sa.Text(), nullable=False),
    sa.Column('letter', sa.LargeBinary(), nullable=True),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('responded_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['application_id'], ['rec_applications.id'], ),
    sa.ForeignKeyConstraint(['approver_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['maker_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['pay_group_id'], ['pay_groups.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('application_id', 'revision')
    )
    op.create_index(op.f('ix_rec_offers_application_id'), 'rec_offers', ['application_id'], unique=False)
    op.create_table('rec_submissions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('operation_key', sa.String(), nullable=False),
    sa.Column('application_id', sa.Integer(), nullable=True),
    sa.Column('candidate_id', sa.Integer(), nullable=True),
    sa.Column('opening_id', sa.Integer(), nullable=True),
    sa.Column('opening_version', sa.Integer(), nullable=True),
    sa.Column('channel', sa.String(), nullable=False),
    sa.Column('source', sa.String(), nullable=False),
    sa.Column('consent_version', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('payload', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['application_id'], ['rec_applications.id'], ),
    sa.ForeignKeyConstraint(['candidate_id'], ['rec_candidates.id'], ),
    sa.ForeignKeyConstraint(['opening_id'], ['rec_openings.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'operation_key')
    )
    op.create_index(op.f('ix_rec_submissions_application_id'), 'rec_submissions', ['application_id'], unique=False)
    op.create_index(op.f('ix_rec_submissions_candidate_id'), 'rec_submissions', ['candidate_id'], unique=False)
    op.create_index(op.f('ix_rec_submissions_tenant_id'), 'rec_submissions', ['tenant_id'], unique=False)
    op.create_table('rec_interview_assignments',
    sa.Column('interview_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('feedback', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['interview_id'], ['rec_interviews.id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['admin_users.id'], ),
    sa.PrimaryKeyConstraint('interview_id', 'user_id')
    )
    op.create_index(op.f('ix_rec_interview_assignments_user_id'), 'rec_interview_assignments', ['user_id'], unique=False)
    op.create_table('rec_prejoin',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('offer_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('notice', sa.Text(), nullable=False),
    sa.Column('email_key', sa.String(), nullable=False),
    sa.Column('consent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('checklist', sa.JSON(), nullable=False),
    sa.Column('draft', sa.Text(), nullable=False),
    sa.Column('reviews', sa.Text(), nullable=False),
    sa.Column('token_hash', sa.String(), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('otp_hash', sa.String(), nullable=True),
    sa.Column('otp_expires', sa.DateTime(timezone=True), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('session_hash', sa.String(), nullable=True),
    sa.Column('session_expires', sa.DateTime(timezone=True), nullable=True),
    sa.Column('employee_id', sa.Integer(), nullable=True),
    sa.Column('planned_date', sa.Date(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['employee_id'], ['employees.id'], ),
    sa.ForeignKeyConstraint(['offer_id'], ['rec_offers.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('employee_id'),
    sa.UniqueConstraint('offer_id'),
    sa.UniqueConstraint('session_hash'),
    sa.UniqueConstraint('token_hash')
    )
    op.create_table('rec_files',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('submission_id', sa.Integer(), nullable=True),
    sa.Column('prejoin_id', sa.Integer(), nullable=True),
    sa.Column('employee_id', sa.Integer(), nullable=True),
    sa.Column('field', sa.String(), nullable=False),
    sa.Column('mime', sa.String(), nullable=False),
    sa.Column('digest', sa.String(), nullable=False),
    sa.Column('content', sa.LargeBinary(), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['employee_id'], ['employees.id'], ),
    sa.ForeignKeyConstraint(['prejoin_id'], ['rec_prejoin.id'], ),
    sa.ForeignKeyConstraint(['submission_id'], ['rec_submissions.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_rec_files_prejoin_id'), 'rec_files', ['prejoin_id'], unique=False)
    op.create_index(op.f('ix_rec_files_submission_id'), 'rec_files', ['submission_id'], unique=False)
    op.create_index(op.f('ix_rec_files_tenant_id'), 'rec_files', ['tenant_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_rec_files_tenant_id'), table_name='rec_files')
    op.drop_index(op.f('ix_rec_files_submission_id'), table_name='rec_files')
    op.drop_index(op.f('ix_rec_files_prejoin_id'), table_name='rec_files')
    op.drop_table('rec_files')
    op.drop_table('rec_prejoin')
    op.drop_index(op.f('ix_rec_interview_assignments_user_id'), table_name='rec_interview_assignments')
    op.drop_table('rec_interview_assignments')
    op.drop_index(op.f('ix_rec_submissions_tenant_id'), table_name='rec_submissions')
    op.drop_index(op.f('ix_rec_submissions_candidate_id'), table_name='rec_submissions')
    op.drop_index(op.f('ix_rec_submissions_application_id'), table_name='rec_submissions')
    op.drop_table('rec_submissions')
    op.drop_index(op.f('ix_rec_offers_application_id'), table_name='rec_offers')
    op.drop_table('rec_offers')
    op.drop_index(op.f('ix_rec_interviews_starts_at'), table_name='rec_interviews')
    op.drop_index(op.f('ix_rec_interviews_application_id'), table_name='rec_interviews')
    op.drop_table('rec_interviews')
    op.drop_index(op.f('ix_rec_board_operations_tenant_id'), table_name='rec_board_operations')
    op.drop_index(op.f('ix_rec_board_operations_posting_id'), table_name='rec_board_operations')
    op.drop_index(op.f('ix_rec_board_operations_next_at'), table_name='rec_board_operations')
    op.drop_table('rec_board_operations')
    op.drop_table('rec_application_forms')
    op.drop_table('rec_publications')
    op.drop_index(op.f('ix_rec_channel_postings_opening_id'), table_name='rec_channel_postings')
    op.drop_table('rec_channel_postings')
    op.drop_index('uq_rec_active_application', table_name='rec_applications', postgresql_where=sa.text('active'), sqlite_where=sa.text('active = 1'))
    op.drop_index('ix_rec_pipeline', table_name='rec_applications')
    op.drop_table('rec_applications')
    op.drop_table('rec_dispatches')
    op.drop_table('rec_settings')
    op.drop_table('rec_import_batches')
    op.drop_index('ix_rec_activity', table_name='rec_events')
    op.drop_table('rec_events')
    op.drop_index(op.f('ix_rec_candidates_tenant_id'), table_name='rec_candidates')
    op.drop_table('rec_candidates')
    op.drop_table('rec_rate_limits')
    op.drop_index("uq_rec_opening_identity", table_name="rec_openings")
