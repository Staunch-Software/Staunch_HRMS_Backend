"""Versioned capacity, approval routing and encrypted private document references."""
import sqlalchemy as sa
from alembic import op

revision = "b7158ac302e1"
down_revision = "b7158ac302e0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("rec_prejoin", sa.Column("optional_documents", sa.JSON()))
    op.add_column("rec_hiring_requests", sa.Column("approved_revision", sa.Integer()))
    op.execute("UPDATE rec_hiring_requests SET approved_revision = revision WHERE status = 'APPROVED'")
    with op.batch_alter_table("rec_hiring_request_versions") as batch:
        batch.add_column(sa.Column("author_id", sa.Integer()))
        batch.create_foreign_key("fk_rec_author", "admin_users", ["author_id"], ["id"])
    op.add_column("rec_opening_versions", sa.Column("target_count", sa.Integer()))
    op.execute("UPDATE rec_opening_versions SET target_count = "
               "(SELECT target_count FROM rec_openings WHERE id = rec_opening_versions.opening_id)")
    op.add_column("rec_offers", sa.Column("approval_route", sa.JSON()))
    op.add_column("rec_files", sa.Column("storage_key", sa.String(64)))


def downgrade():
    db = op.get_bind()
    for query in ("SELECT 1 FROM rec_prejoin WHERE CAST(optional_documents AS TEXT) NOT IN ('null', '[]')",
                  "SELECT 1 FROM rec_files WHERE storage_key IS NOT NULL",
                  "SELECT 1 FROM rec_hiring_requests WHERE approved_revision IS NOT NULL AND status <> 'APPROVED'",
                  "SELECT 1 FROM rec_offers WHERE approval_route IS NOT NULL AND status IN ('DRAFT', 'PENDING')"):
        if db.execute(sa.text(query)).first():
            raise RuntimeError("Resolve optional checklists, private files and pending reviews before downgrade.")
    op.drop_column("rec_prejoin", "optional_documents")
    op.drop_column("rec_files", "storage_key")
    op.drop_column("rec_offers", "approval_route")
    op.drop_column("rec_opening_versions", "target_count")
    with op.batch_alter_table("rec_hiring_request_versions") as batch:
        batch.drop_constraint("fk_rec_author", type_="foreignkey")
        batch.drop_column("author_id")
    op.drop_column("rec_hiring_requests", "approved_revision")
