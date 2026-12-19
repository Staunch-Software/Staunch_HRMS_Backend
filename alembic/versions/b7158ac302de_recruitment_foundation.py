"""Create the Recruitment company, requisition and draft vacancy tables."""

from alembic import op
import sqlalchemy as sa

revision = "b7158ac302de"
down_revision = "d7f2b9c4e1a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('rec_tenants',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('slug', sa.String(length=80), nullable=False),
    sa.Column('name', sa.String(length=150), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('approval_chain', sa.String(length=20), nullable=False),
    sa.Column('policy_version', sa.Integer(), nullable=False),
    sa.Column('manager_approver_id', sa.Integer(), nullable=True),
    sa.Column('hr_approver_id', sa.Integer(), nullable=False),
    sa.Column('finance_approver_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['finance_approver_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['hr_approver_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['manager_approver_id'], ['admin_users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('slug')
    )
    op.create_table('rec_departments',
    sa.Column('department_id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['department_id'], ['departments.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.PrimaryKeyConstraint('department_id'),
    sa.UniqueConstraint('tenant_id', 'department_id', name='uq_rec_departments_tenant_department')
    )
    op.create_table('rec_hiring_requests',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('requester_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['requester_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'id', name='uq_rec_requests_tenant_id')
    )
    op.create_index('ix_rec_requests_tenant_status', 'rec_hiring_requests', ['tenant_id', 'status'], unique=False)
    op.create_table('rec_members',
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['rec_tenants.id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['admin_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('tenant_id', 'user_id')
    )
    op.create_index('ix_rec_members_user', 'rec_members', ['user_id'], unique=False)
    op.create_table('rec_hiring_request_versions',
    sa.Column('request_id', sa.Integer(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('department_id', sa.Integer(), nullable=False),
    sa.Column('designation_id', sa.Integer(), nullable=False),
    sa.Column('hiring_manager_id', sa.Integer(), nullable=False),
    sa.Column('replaces_employee_id', sa.Integer(), nullable=True),
    sa.Column('department_name', sa.String(length=150), nullable=False),
    sa.Column('designation_name', sa.String(length=150), nullable=False),
    sa.Column('hiring_manager_name', sa.String(length=310), nullable=False),
    sa.Column('replacement_employee_name', sa.String(length=310), nullable=True),
    sa.Column('headcount', sa.Integer(), nullable=False),
    sa.Column('request_type', sa.String(length=20), nullable=False),
    sa.Column('employment_type', sa.String(length=30), nullable=False),
    sa.Column('work_location', sa.String(length=150), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('annual_budget', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('salary_min', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('salary_max', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('target_join_date', sa.Date(), nullable=False),
    sa.Column('justification', sa.Text(), nullable=False),
    sa.Column('qualifications', sa.Text(), nullable=False),
    sa.Column('experience_min', sa.Numeric(precision=4, scale=1), nullable=False),
    sa.Column('experience_max', sa.Numeric(precision=4, scale=1), nullable=False),
    sa.Column('skills', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint('headcount > 0 AND salary_min >= 0 AND salary_max >= salary_min', name='ck_rec_request_range'),
    sa.ForeignKeyConstraint(['designation_id'], ['designations.id'], ),
    sa.ForeignKeyConstraint(['hiring_manager_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['tenant_id', 'department_id'], ['rec_departments.tenant_id', 'rec_departments.department_id'], ),
    sa.ForeignKeyConstraint(['tenant_id', 'request_id'], ['rec_hiring_requests.tenant_id', 'rec_hiring_requests.id'], ),
    sa.PrimaryKeyConstraint('request_id', 'revision')
    )
    op.create_table('rec_hiring_approvals',
    sa.Column('request_id', sa.Integer(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('sequence', sa.Integer(), nullable=False),
    sa.Column('approver_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('policy_version', sa.Integer(), nullable=False),
    sa.Column('decision', sa.String(length=20), nullable=True),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['approver_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['request_id', 'revision'], ['rec_hiring_request_versions.request_id', 'rec_hiring_request_versions.revision'], ),
    sa.PrimaryKeyConstraint('request_id', 'revision', 'sequence')
    )
    op.create_index('ix_rec_approvals_actor', 'rec_hiring_approvals', ['approver_id', 'request_id'], unique=False)
    op.create_table('rec_openings',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('tenant_id', sa.Integer(), nullable=False),
    sa.Column('request_id', sa.Integer(), nullable=False),
    sa.Column('request_revision', sa.Integer(), nullable=False),
    sa.Column('assigned_recruiter_id', sa.Integer(), nullable=False),
    sa.Column('slug', sa.String(length=100), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('target_count', sa.Integer(), nullable=False),
    sa.Column('filled_count', sa.Integer(), nullable=False),
    sa.Column('current_version', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint('target_count > 0 AND filled_count >= 0 AND filled_count <= target_count', name='ck_rec_openings_counts'),
    sa.ForeignKeyConstraint(['assigned_recruiter_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['request_id', 'request_revision'], ['rec_hiring_request_versions.request_id', 'rec_hiring_request_versions.revision'], ),
    sa.ForeignKeyConstraint(['tenant_id', 'request_id'], ['rec_hiring_requests.tenant_id', 'rec_hiring_requests.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'slug', name='uq_rec_openings_tenant_slug')
    )
    op.create_index('ix_rec_openings_request', 'rec_openings', ['request_id'], unique=False)
    op.create_table('rec_opening_versions',
    sa.Column('opening_id', sa.Integer(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('title', sa.String(length=150), nullable=False),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('city', sa.String(length=100), nullable=False),
    sa.Column('country', sa.String(length=2), nullable=False),
    sa.Column('workplace_type', sa.String(length=20), nullable=False),
    sa.Column('employment_type', sa.String(length=30), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('salary_min', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('salary_max', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('experience_min', sa.Numeric(precision=4, scale=1), nullable=False),
    sa.Column('experience_max', sa.Numeric(precision=4, scale=1), nullable=False),
    sa.Column('skills', sa.Text(), nullable=False),
    sa.Column('qualifications', sa.Text(), nullable=False),
    sa.Column('benefits', sa.Text(), nullable=False),
    sa.Column('deadline', sa.Date(), nullable=False),
    sa.Column('visibility', sa.String(length=20), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint('salary_min >= 0 AND salary_max >= salary_min', name='ck_rec_opening_salary'),
    sa.ForeignKeyConstraint(['opening_id'], ['rec_openings.id'], ),
    sa.PrimaryKeyConstraint('opening_id', 'version')
    )


def downgrade() -> None:
    op.drop_table('rec_opening_versions')
    op.drop_index('ix_rec_openings_request', table_name='rec_openings')
    op.drop_table('rec_openings')
    op.drop_index('ix_rec_approvals_actor', table_name='rec_hiring_approvals')
    op.drop_table('rec_hiring_approvals')
    op.drop_table('rec_hiring_request_versions')
    op.drop_index('ix_rec_members_user', table_name='rec_members')
    op.drop_table('rec_members')
    op.drop_index('ix_rec_requests_tenant_status', table_name='rec_hiring_requests')
    op.drop_table('rec_hiring_requests')
    op.drop_table('rec_departments')
    op.drop_table('rec_tenants')
