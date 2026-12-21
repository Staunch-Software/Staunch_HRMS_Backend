"""Preserve creator attribution and validate correction chains.

Revision ID: d8a4c1e7f902
Revises: b7d3e1a9c642
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d8a4c1e7f902"
down_revision: Union[str, None] = "b7d3e1a9c642"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD_CREATOR_CHECK = "NEW.created_by_user_id IS DISTINCT FROM OLD.created_by_user_id"
_NEW_CREATOR_CHECK = """(
    NEW.created_by_user_id IS DISTINCT FROM OLD.created_by_user_id AND NOT (
        OLD.created_by_user_id IS NOT NULL AND NEW.created_by_user_id IS NULL
        AND pg_trigger_depth() > 1
        AND NOT EXISTS (SELECT 1 FROM admin_users WHERE id = OLD.created_by_user_id)
    )
)"""


def _replace_creator_guard(old: str, new: str) -> None:
    op.execute(f"""
        DO $migration$
        DECLARE definition text;
        BEGIN
            SELECT pg_get_functiondef('guard_appointment_letter_version_update()'::regprocedure)
              INTO definition;
            IF length(definition) - length(replace(definition, $old${old}$old$, ''))
               <> length($old${old}$old$) THEN
                RAISE EXCEPTION 'Unexpected appointment letter version guard definition';
            END IF;
            EXECUTE replace(definition, $old${old}$old$, $new${new}$new$);
        END
        $migration$;
    """)


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE appointment_letter_versions IN SHARE ROW EXCLUSIVE MODE")
    invalid_id = connection.execute(sa.text("""
        SELECT v.id FROM appointment_letter_versions v
        LEFT JOIN appointment_letter_versions p ON p.id = v.supersedes_version_id
        WHERE v.supersedes_version_id IS NOT NULL AND (
            p.id IS NULL OR p.letter_id <> v.letter_id OR p.status <> 'REJECTED'
            OR p.version_number >= v.version_number
        )
        LIMIT 1
    """)).scalar_one_or_none()
    if invalid_id is not None:
        raise RuntimeError(f"Appointment Letter version {invalid_id} has an invalid correction chain.")

    op.add_column(
        "appointment_letter_versions",
        sa.Column("created_by_name_snapshot", sa.String(length=150), nullable=True),
    )
    op.execute("""
        UPDATE appointment_letter_versions
        SET created_by_name_snapshot = (
            SELECT username FROM admin_users WHERE id = appointment_letter_versions.created_by_user_id
        )
        WHERE created_by_user_id IS NOT NULL
    """)
    if connection.dialect.name != "postgresql":
        return

    _replace_creator_guard(_OLD_CREATOR_CHECK, _NEW_CREATOR_CHECK)
    op.execute("""
        CREATE FUNCTION guard_appointment_letter_creator_snapshot()
        RETURNS trigger AS $$
        DECLARE creator_name text;
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.created_by_user_id IS NULL THEN
                    IF NEW.created_by_name_snapshot IS NOT NULL THEN
                        RAISE EXCEPTION 'Creator snapshot requires a creator';
                    END IF;
                ELSE
                    SELECT username INTO creator_name FROM admin_users
                    WHERE id = NEW.created_by_user_id FOR KEY SHARE;
                    IF NOT FOUND OR (NEW.created_by_name_snapshot IS NOT NULL
                        AND NEW.created_by_name_snapshot IS DISTINCT FROM creator_name) THEN
                        RAISE EXCEPTION 'Invalid appointment letter creator snapshot';
                    END IF;
                    NEW.created_by_name_snapshot := creator_name;
                END IF;
            ELSE
                IF NEW.created_by_name_snapshot IS DISTINCT FROM OLD.created_by_name_snapshot THEN
                    RAISE EXCEPTION 'Appointment letter creator snapshot is immutable';
                END IF;
                IF NEW.created_by_user_id IS DISTINCT FROM OLD.created_by_user_id AND NOT (
                    OLD.created_by_user_id IS NOT NULL AND NEW.created_by_user_id IS NULL
                    AND pg_trigger_depth() > 1
                    AND NOT EXISTS (SELECT 1 FROM admin_users WHERE id = OLD.created_by_user_id)
                ) THEN
                    RAISE EXCEPTION 'Appointment letter creator cannot be changed directly';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_appointment_letter_creator_snapshot_guard
        BEFORE INSERT OR UPDATE ON appointment_letter_versions
        FOR EACH ROW EXECUTE FUNCTION guard_appointment_letter_creator_snapshot()
    """)
    op.execute("""
        CREATE FUNCTION guard_appointment_letter_correction()
        RETURNS trigger AS $$
        DECLARE check_sequence boolean := TG_OP = 'INSERT';
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                check_sequence := NEW.letter_id IS DISTINCT FROM OLD.letter_id
                    OR NEW.version_number IS DISTINCT FROM OLD.version_number;
            END IF;
            IF check_sequence THEN
                PERFORM 1 FROM appointment_letters WHERE id = NEW.letter_id FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Appointment letter does not exist';
                END IF;
                IF EXISTS (
                    SELECT 1 FROM appointment_letter_versions v
                    WHERE v.letter_id = NEW.letter_id
                      AND v.id IS DISTINCT FROM NEW.id
                      AND v.version_number >= NEW.version_number
                ) THEN
                    RAISE EXCEPTION 'Appointment letter version numbers must increase';
                END IF;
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
    op.execute("""
        CREATE TRIGGER trg_appointment_letter_correction_guard
        BEFORE INSERT OR UPDATE OF supersedes_version_id, letter_id, version_number
        ON appointment_letter_versions
        FOR EACH ROW EXECUTE FUNCTION guard_appointment_letter_correction()
    """)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.execute(sa.text("""
        SELECT 1 FROM appointment_letter_versions
        WHERE created_by_name_snapshot IS NOT NULL LIMIT 1
    """)).first():
        raise RuntimeError("Downgrade would discard Appointment Letter creator audit snapshots.")
    if connection.dialect.name == "postgresql":
        op.execute("DROP TRIGGER trg_appointment_letter_correction_guard ON appointment_letter_versions")
        op.execute("DROP FUNCTION guard_appointment_letter_correction()")
        op.execute("DROP TRIGGER trg_appointment_letter_creator_snapshot_guard ON appointment_letter_versions")
        op.execute("DROP FUNCTION guard_appointment_letter_creator_snapshot()")
        _replace_creator_guard(_NEW_CREATOR_CHECK, _OLD_CREATOR_CHECK)
    op.drop_column("appointment_letter_versions", "created_by_name_snapshot")
