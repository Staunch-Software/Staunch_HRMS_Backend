"""Protect correction lineage, decision attribution and legacy PDF integrity.

Revision ID: e2f4a8c91b63
Revises: d8a4c1e7f902
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e2f4a8c91b63"
down_revision: Union[str, None] = "d8a4c1e7f902"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PDF_METADATA_CHECK = (
    "(pdf_storage_key IS NULL AND pdf_filename IS NULL AND pdf_mime_type IS NULL "
    "AND pdf_size_bytes IS NULL AND pdf_sha256 IS NULL) OR "
    "(pdf_storage_key IS NOT NULL AND pdf_filename IS NOT NULL "
    "AND pdf_mime_type IS NOT NULL AND pdf_mime_type = 'application/pdf' "
    "AND pdf_size_bytes IS NOT NULL AND pdf_size_bytes > 0 "
    "AND pdf_sha256 IS NOT NULL AND length(pdf_sha256) = 64)"
)


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE appointment_letter_versions IN SHARE ROW EXCLUSIVE MODE")
    invalid_lineage = connection.execute(sa.text("""
        SELECT v.id FROM appointment_letter_versions v
        WHERE v.supersedes_version_id IS NULL AND EXISTS (
            SELECT 1 FROM appointment_letter_versions earlier
            WHERE earlier.letter_id = v.letter_id
              AND earlier.version_number < v.version_number
        ) LIMIT 1
    """)).scalar_one_or_none()
    if invalid_lineage is not None:
        raise RuntimeError(
            f"Appointment Letter version {invalid_lineage} has no correction predecessor."
        )
    invalid_pdf = connection.execute(sa.text(f"""
        SELECT id FROM appointment_letter_versions
        WHERE NOT ({PDF_METADATA_CHECK}) LIMIT 1
    """)).scalar_one_or_none()
    if invalid_pdf is not None:
        raise RuntimeError(
            f"Appointment Letter version {invalid_pdf} has incomplete PDF metadata; "
            "remediate it before upgrading."
        )
    op.add_column(
        "appointment_letter_versions",
        sa.Column("preview_revision", sa.Integer(), nullable=False, server_default="0"),
    )
    names = (
        ("manager_action_by_user_id", "manager_action_by_name_snapshot"),
        ("hr_action_by_user_id", "hr_action_by_name_snapshot"),
        ("published_by_user_id", "published_by_name_snapshot"),
    )
    for actor, snapshot in names:
        op.add_column(
            "appointment_letter_versions",
            sa.Column(snapshot, sa.String(length=150), nullable=True),
        )
        op.execute(f"""
            UPDATE appointment_letter_versions SET {snapshot} = (
                SELECT username FROM admin_users WHERE id = appointment_letter_versions.{actor}
            ) WHERE {actor} IS NOT NULL
        """)

    with op.batch_alter_table("appointment_letter_versions") as batch:
        batch.drop_constraint("ck_appointment_letter_version_pdf_metadata", type_="check")
        batch.create_check_constraint("ck_appointment_letter_version_pdf_metadata", PDF_METADATA_CHECK)

    if connection.dialect.name != "postgresql":
        return

    op.execute("""
        CREATE OR REPLACE FUNCTION guard_appointment_letter_correction()
        RETURNS trigger AS $$
        DECLARE check_sequence boolean := TG_OP = 'INSERT';
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                check_sequence := NEW.letter_id IS DISTINCT FROM OLD.letter_id
                    OR NEW.version_number IS DISTINCT FROM OLD.version_number;
                IF OLD.supersedes_version_id IS NOT NULL AND NEW.supersedes_version_id IS NULL THEN
                    RAISE EXCEPTION 'A correction cannot remove its predecessor';
                END IF;
            END IF;
            IF check_sequence THEN
                UPDATE appointment_letters SET updated_at = updated_at WHERE id = NEW.letter_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Appointment letter does not exist';
                END IF;
                IF EXISTS (
                    SELECT 1 FROM appointment_letter_versions v
                    WHERE v.letter_id = NEW.letter_id AND v.id IS DISTINCT FROM NEW.id
                      AND v.version_number >= NEW.version_number
                ) THEN
                    RAISE EXCEPTION 'Appointment letter version numbers must increase';
                END IF;
            END IF;
            IF NEW.supersedes_version_id IS NULL AND EXISTS (
                SELECT 1 FROM appointment_letter_versions v
                WHERE v.letter_id = NEW.letter_id AND v.id IS DISTINCT FROM NEW.id
                  AND v.version_number < NEW.version_number
            ) THEN
                RAISE EXCEPTION 'A correction requires a rejected predecessor';
            END IF;
            IF NEW.supersedes_version_id IS NOT NULL THEN
                PERFORM 1 FROM appointment_letter_versions p
                WHERE p.id = NEW.supersedes_version_id
                  AND p.id IS DISTINCT FROM NEW.id
                  AND p.letter_id = NEW.letter_id
                  AND p.status = 'REJECTED'
                  AND p.version_number < NEW.version_number
                FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Correction must supersede a rejected lower-numbered version of the same letter';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    actor_checks = "\n".join(f"""
        IF TG_OP = 'INSERT' THEN
            IF NEW.{snapshot} IS NOT NULL THEN
                RAISE EXCEPTION 'New drafts cannot contain decision actor snapshots';
            END IF;
        ELSIF NEW.{actor} IS DISTINCT FROM OLD.{actor} THEN
            IF OLD.{actor} IS NULL AND NEW.{actor} IS NOT NULL AND OLD.{snapshot} IS NULL THEN
                SELECT username INTO actual_name FROM admin_users
                WHERE id = NEW.{actor} FOR KEY SHARE;
                IF NOT FOUND OR (NEW.{snapshot} IS NOT NULL
                    AND NEW.{snapshot} IS DISTINCT FROM actual_name) THEN
                    RAISE EXCEPTION 'Decision actor snapshot does not match the account';
                END IF;
                NEW.{snapshot} := actual_name;
            ELSIF NOT (
                OLD.{actor} IS NOT NULL AND NEW.{actor} IS NULL
                AND NEW.{snapshot} IS NOT DISTINCT FROM OLD.{snapshot}
                AND pg_trigger_depth() > 1
                AND NOT EXISTS (SELECT 1 FROM admin_users WHERE id = OLD.{actor})
            ) THEN
                RAISE EXCEPTION 'Decision actor cannot be changed directly';
            END IF;
        ELSIF NEW.{snapshot} IS DISTINCT FROM OLD.{snapshot} THEN
            RAISE EXCEPTION 'Decision actor snapshot is immutable';
        END IF;
    """ for actor, snapshot in names)
    op.execute(f"""
        CREATE FUNCTION guard_appointment_letter_decision_actors()
        RETURNS trigger AS $$
        DECLARE actual_name text;
        BEGIN
            {actor_checks}
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_appointment_letter_decision_actor_guard
        BEFORE INSERT OR UPDATE ON appointment_letter_versions
        FOR EACH ROW EXECUTE FUNCTION guard_appointment_letter_decision_actors()
    """)
    op.execute("""
        CREATE FUNCTION guard_appointment_letter_preview_revision()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.preview_revision IS DISTINCT FROM OLD.preview_revision THEN
                RAISE EXCEPTION 'Preview revision cannot be changed directly';
            END IF;
            IF OLD.status = 'DRAFT' AND NEW.status = 'DRAFT' AND (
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
                NEW.pdf_snapshot_sha256 IS DISTINCT FROM OLD.pdf_snapshot_sha256
            ) THEN
                NEW.preview_revision := OLD.preview_revision + 1;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_appointment_letter_preview_revision_guard
        BEFORE UPDATE ON appointment_letter_versions
        FOR EACH ROW EXECUTE FUNCTION guard_appointment_letter_preview_revision()
    """)
    op.execute("""
        CREATE FUNCTION quarantine_appointment_letter_legacy_pdf()
        RETURNS trigger AS $$
        BEGIN
            IF OLD.status <> 'DRAFT' AND NEW.status IS DISTINCT FROM OLD.status
               AND NEW.status <> 'REJECTED'
               AND (OLD.pdf_snapshot_sha256 IS NULL
                    OR OLD.pdf_snapshot_sha256 !~ '^[0-9a-f]{64}$') THEN
                RAISE EXCEPTION 'Legacy appointment letter PDF is quarantined';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_appointment_letter_legacy_pdf_quarantine
        BEFORE UPDATE ON appointment_letter_versions
        FOR EACH ROW EXECUTE FUNCTION quarantine_appointment_letter_legacy_pdf()
    """)


def downgrade() -> None:
    raise RuntimeError(
        "This security migration is irreversible: restore a verified backup in a "
        "write-free maintenance window rather than discarding audit snapshots."
    )
