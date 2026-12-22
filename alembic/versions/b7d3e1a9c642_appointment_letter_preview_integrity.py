"""Bind draft PDFs to their snapshots and enforce template provenance.

Revision ID: b7d3e1a9c642
Revises: a41e9c2d7b6f
"""
import hashlib
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b7d3e1a9c642"
down_revision: Union[str, None] = "a41e9c2d7b6f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    connection = op.get_bind()
    rows = connection.execute(sa.text("""
        SELECT v.id, v.template_version_number, v.template_content_snapshot,
               v.template_content_sha256, t.version_number, t.content,
               t.content_sha256, t.status, t.approved_at, t.approved_by_username
        FROM appointment_letter_versions v
        LEFT JOIN appointment_letter_templates t ON t.id = v.template_id
        WHERE v.source_type = 'TEMPLATE'
    """)).mappings()
    for row in rows:
        content = row["content"]
        if (
            row["status"] not in ("APPROVED", "RETIRED")
            or row["approved_at"] is None
            or not row["approved_by_username"]
            or not row["approved_by_username"].strip()
            or row["template_version_number"] != row["version_number"]
            or not isinstance(content, str)
            or row["template_content_snapshot"] != content
            or row["template_content_sha256"] != row["content_sha256"]
            or hashlib.sha256(content.encode("utf-8")).hexdigest()
            != row["content_sha256"]
        ):
            raise RuntimeError(
                f"Appointment Letter version {row['id']} has inconsistent template provenance."
            )

    op.add_column(
        "appointment_letter_versions",
        sa.Column("pdf_snapshot_sha256", sa.String(length=64), nullable=True),
    )
    if connection.dialect.name == "postgresql":
        op.execute("""
            CREATE FUNCTION guard_appointment_letter_pdf_snapshot()
            RETURNS trigger AS $$
            BEGIN
                IF OLD.status <> 'DRAFT' AND
                   NEW.pdf_snapshot_sha256 IS DISTINCT FROM OLD.pdf_snapshot_sha256 THEN
                    RAISE EXCEPTION 'Submitted PDF snapshot binding is immutable';
                END IF;
                IF OLD.status = 'DRAFT' AND NEW.status <> 'DRAFT' AND (
                    NEW.pdf_snapshot_sha256 IS NULL OR
                    NEW.pdf_snapshot_sha256 IS DISTINCT FROM OLD.pdf_snapshot_sha256
                ) THEN
                    RAISE EXCEPTION 'Submission requires the stored PDF snapshot binding';
                END IF;
                IF OLD.status = 'DRAFT' AND NEW.status = 'DRAFT' AND (
                    NEW.source_type IS DISTINCT FROM OLD.source_type OR
                    NEW.template_id IS DISTINCT FROM OLD.template_id OR
                    NEW.template_version_number IS DISTINCT FROM OLD.template_version_number OR
                    NEW.template_content_sha256 IS DISTINCT FROM OLD.template_content_sha256 OR
                    NEW.template_content_snapshot IS DISTINCT FROM OLD.template_content_snapshot OR
                    NEW.employee_details_snapshot IS DISTINCT FROM OLD.employee_details_snapshot OR
                    NEW.compensation_snapshot IS DISTINCT FROM OLD.compensation_snapshot OR
                    NEW.employment_terms_snapshot IS DISTINCT FROM OLD.employment_terms_snapshot
                ) AND NEW.pdf_storage_key IS NOT DISTINCT FROM OLD.pdf_storage_key THEN
                    NEW.pdf_snapshot_sha256 := NULL;
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """)
        op.execute("""
            CREATE TRIGGER trg_appointment_letter_pdf_snapshot_guard
            BEFORE UPDATE ON appointment_letter_versions
            FOR EACH ROW EXECUTE FUNCTION guard_appointment_letter_pdf_snapshot()
        """)
        op.execute("""
            CREATE FUNCTION guard_appointment_letter_template_provenance()
            RETURNS trigger AS $$
            BEGIN
                IF NEW.source_type = 'TEMPLATE' AND (
                    TG_OP = 'INSERT' OR
                    NEW.source_type IS DISTINCT FROM OLD.source_type OR
                    NEW.template_id IS DISTINCT FROM OLD.template_id OR
                    NEW.template_version_number IS DISTINCT FROM OLD.template_version_number OR
                    NEW.template_content_sha256 IS DISTINCT FROM OLD.template_content_sha256 OR
                    NEW.template_content_snapshot IS DISTINCT FROM OLD.template_content_snapshot
                ) THEN
                    PERFORM 1 FROM appointment_letter_templates t
                    WHERE t.id = NEW.template_id AND t.status = 'APPROVED'
                      AND t.approved_at IS NOT NULL AND t.approved_by_username IS NOT NULL
                      AND length(trim(t.approved_by_username)) > 0
                      AND t.version_number = NEW.template_version_number
                      AND t.content = NEW.template_content_snapshot
                      AND t.content_sha256 = NEW.template_content_sha256
                    FOR UPDATE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'Template snapshot must match an approved template';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """)
        op.execute("""
            CREATE TRIGGER trg_appointment_letter_template_provenance_guard
            BEFORE INSERT OR UPDATE ON appointment_letter_versions
            FOR EACH ROW EXECUTE FUNCTION guard_appointment_letter_template_provenance()
        """)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_appointment_letter_template_provenance_guard ON appointment_letter_versions")
        op.execute("DROP FUNCTION IF EXISTS guard_appointment_letter_template_provenance()")
        op.execute("DROP TRIGGER IF EXISTS trg_appointment_letter_pdf_snapshot_guard ON appointment_letter_versions")
        op.execute("DROP FUNCTION IF EXISTS guard_appointment_letter_pdf_snapshot()")
    op.drop_column("appointment_letter_versions", "pdf_snapshot_sha256")
