"""Persist selected appointment-letter template content per version.

Revision ID: a41e9c2d7b6f
Revises: 68fb6a212343
"""
import hashlib
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a41e9c2d7b6f"
down_revision: Union[str, None] = "68fb6a212343"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


OLD_TEMPLATE_SOURCE_CHECK = (
    "(source_type = 'TEMPLATE' AND template_id IS NOT NULL "
    "AND template_version_number IS NOT NULL AND template_content_sha256 IS NOT NULL) "
    "OR (source_type = 'UPLOAD' AND template_id IS NULL "
    "AND template_version_number IS NULL AND template_content_sha256 IS NULL)"
)
NEW_TEMPLATE_SOURCE_CHECK = (
    "(source_type = 'TEMPLATE' AND template_id IS NOT NULL "
    "AND template_version_number IS NOT NULL AND template_content_sha256 IS NOT NULL "
    "AND template_content_snapshot IS NOT NULL) "
    "OR (source_type = 'UPLOAD' AND template_id IS NULL "
    "AND template_version_number IS NULL AND template_content_sha256 IS NULL "
    "AND template_content_snapshot IS NULL)"
)


def upgrade() -> None:
    op.add_column(
        "appointment_letter_versions",
        sa.Column("template_content_snapshot", sa.Text(), nullable=True),
    )

    versions = sa.table(
        "appointment_letter_versions",
        sa.column("id", sa.Integer()),
        sa.column("source_type", sa.String()),
        sa.column("template_id", sa.Integer()),
        sa.column("template_version_number", sa.Integer()),
        sa.column("template_content_sha256", sa.String()),
        sa.column("template_content_snapshot", sa.Text()),
    )
    templates = sa.table(
        "appointment_letter_templates",
        sa.column("id", sa.Integer()),
        sa.column("content", sa.Text()),
        sa.column("content_sha256", sa.String()),
        sa.column("version_number", sa.Integer()),
        sa.column("status", sa.String()),
        sa.column("approved_at", sa.DateTime()),
        sa.column("approved_by_username", sa.String()),
    )
    connection = op.get_bind()
    rows = connection.execute(
        sa.select(
            versions.c.id,
            versions.c.template_content_sha256,
            versions.c.template_version_number,
            templates.c.content,
            templates.c.content_sha256,
            templates.c.version_number,
            templates.c.status,
            templates.c.approved_at,
            templates.c.approved_by_username,
        )
        .select_from(versions.outerjoin(templates, versions.c.template_id == templates.c.id))
        .where(versions.c.source_type == "TEMPLATE")
    ).mappings()
    for row in rows:
        content = row["content"]
        if (
            row["status"] not in ("APPROVED", "RETIRED")
            or row["approved_at"] is None
            or not row["approved_by_username"]
            or not row["approved_by_username"].strip()
            or row["template_version_number"] != row["version_number"]
            or not isinstance(content, str)
        ):
            raise RuntimeError(
                "Cannot snapshot an unapproved or mismatched appointment-letter template."
            )
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if digest != row["content_sha256"] or digest != row["template_content_sha256"]:
            raise RuntimeError(
                "Cannot snapshot an appointment-letter template whose stored content "
                "does not match its approved SHA-256 metadata."
            )
        connection.execute(
            versions.update()
            .where(versions.c.id == row["id"])
            .values(template_content_snapshot=content)
        )

    with op.batch_alter_table("appointment_letter_versions") as batch:
        batch.drop_constraint(
            "ck_appointment_letter_version_template_source", type_="check"
        )
        batch.create_check_constraint(
            "ck_appointment_letter_version_template_source",
            NEW_TEMPLATE_SOURCE_CHECK,
        )

    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE OR REPLACE FUNCTION guard_appointment_letter_template_snapshot()
            RETURNS trigger AS $$
            BEGIN
                IF (OLD.status <> 'DRAFT' OR NEW.status <> 'DRAFT')
                   AND NEW.template_content_snapshot IS DISTINCT FROM OLD.template_content_snapshot THEN
                    RAISE EXCEPTION 'Submitted appointment letter template snapshots are immutable';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
        """)
        op.execute("""
            CREATE TRIGGER trg_appointment_letter_template_snapshot_guard
            BEFORE UPDATE OF template_content_snapshot ON appointment_letter_versions
            FOR EACH ROW
            EXECUTE FUNCTION guard_appointment_letter_template_snapshot();
        """)
        op.execute("""
            CREATE OR REPLACE FUNCTION guard_appointment_letter_submission_content()
            RETURNS trigger AS $$
            BEGIN
                IF OLD.status = 'DRAFT' AND NEW.status <> 'DRAFT' AND (
                    NEW.letter_id IS DISTINCT FROM OLD.letter_id OR
                    NEW.version_number IS DISTINCT FROM OLD.version_number OR
                    NEW.supersedes_version_id IS DISTINCT FROM OLD.supersedes_version_id OR
                    NEW.source_type IS DISTINCT FROM OLD.source_type OR
                    NEW.template_id IS DISTINCT FROM OLD.template_id OR
                    NEW.template_version_number IS DISTINCT FROM OLD.template_version_number OR
                    NEW.template_content_sha256 IS DISTINCT FROM OLD.template_content_sha256 OR
                    NEW.template_content_snapshot IS DISTINCT FROM OLD.template_content_snapshot OR
                    NEW.employee_details_snapshot IS DISTINCT FROM OLD.employee_details_snapshot OR
                    NEW.compensation_snapshot IS DISTINCT FROM OLD.compensation_snapshot OR
                    NEW.employment_terms_snapshot IS DISTINCT FROM OLD.employment_terms_snapshot OR
                    NEW.pdf_storage_key IS DISTINCT FROM OLD.pdf_storage_key OR
                    NEW.pdf_filename IS DISTINCT FROM OLD.pdf_filename OR
                    NEW.pdf_mime_type IS DISTINCT FROM OLD.pdf_mime_type OR
                    NEW.pdf_size_bytes IS DISTINCT FROM OLD.pdf_size_bytes OR
                    NEW.pdf_sha256 IS DISTINCT FROM OLD.pdf_sha256 OR
                    NEW.created_by_user_id IS DISTINCT FROM OLD.created_by_user_id OR
                    NEW.created_at IS DISTINCT FROM OLD.created_at
                ) THEN
                    RAISE EXCEPTION 'Appointment letter content cannot change while submitting';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
        """)
        op.execute("""
            CREATE TRIGGER trg_appointment_letter_submission_content_guard
            BEFORE UPDATE ON appointment_letter_versions
            FOR EACH ROW
            EXECUTE FUNCTION guard_appointment_letter_submission_content();
        """)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS trg_appointment_letter_template_snapshot_guard "
            "ON appointment_letter_versions"
        )
        op.execute(
            "DROP TRIGGER IF EXISTS trg_appointment_letter_submission_content_guard "
            "ON appointment_letter_versions"
        )
        op.execute(
            "DROP FUNCTION IF EXISTS guard_appointment_letter_template_snapshot()"
        )
        op.execute(
            "DROP FUNCTION IF EXISTS guard_appointment_letter_submission_content()"
        )

    with op.batch_alter_table("appointment_letter_versions") as batch:
        batch.drop_constraint(
            "ck_appointment_letter_version_template_source", type_="check"
        )
        batch.create_check_constraint(
            "ck_appointment_letter_version_template_source",
            OLD_TEMPLATE_SOURCE_CHECK,
        )
        batch.drop_column("template_content_snapshot")
