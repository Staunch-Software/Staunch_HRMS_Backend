"""Restrict audit-actor nullification to actual account deletion.

Revision ID: f3b7c8d91e42
Revises: e2f4a8c91b63
"""
from typing import Sequence, Union

from alembic import op

revision: str = "f3b7c8d91e42"
down_revision: Union[str, None] = "e2f4a8c91b63"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        CREATE FUNCTION guard_appointment_letter_event_actor_deletion()
        RETURNS trigger AS $$
        DECLARE actual_name text;
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.actor_user_id IS NOT NULL THEN
                    SELECT username INTO actual_name FROM admin_users
                    WHERE id = NEW.actor_user_id FOR KEY SHARE;
                    IF NOT FOUND OR NEW.actor_username IS DISTINCT FROM actual_name THEN
                        RAISE EXCEPTION 'Event actor snapshot does not match the account';
                    END IF;
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.actor_user_id IS DISTINCT FROM OLD.actor_user_id AND NOT (
                OLD.actor_user_id IS NOT NULL AND NEW.actor_user_id IS NULL
                AND pg_trigger_depth() > 1
                AND NOT EXISTS (SELECT 1 FROM admin_users WHERE id = OLD.actor_user_id)
            ) THEN
                RAISE EXCEPTION 'Appointment letter event actor cannot be changed directly';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_appointment_letter_event_actor_deletion_guard
        BEFORE INSERT OR UPDATE OF actor_user_id ON appointment_letter_events
        FOR EACH ROW EXECUTE FUNCTION guard_appointment_letter_event_actor_deletion()
    """)
    op.execute("""
        CREATE FUNCTION guard_appointment_letter_template_approver_deletion()
        RETURNS trigger AS $$
        DECLARE actual_name text;
        BEGIN
            IF OLD.status = 'DRAFT' AND NEW.status = 'APPROVED' THEN
                SELECT username INTO actual_name FROM admin_users
                WHERE id = NEW.approved_by_user_id FOR KEY SHARE;
                IF NOT FOUND OR NEW.approved_by_username IS DISTINCT FROM actual_name THEN
                    RAISE EXCEPTION 'Template approver snapshot does not match the account';
                END IF;
            END IF;
            IF OLD.status IN ('APPROVED', 'RETIRED')
               AND NEW.approved_by_user_id IS DISTINCT FROM OLD.approved_by_user_id
               AND NOT (
                   OLD.approved_by_user_id IS NOT NULL AND NEW.approved_by_user_id IS NULL
                   AND pg_trigger_depth() > 1
                   AND NOT EXISTS (SELECT 1 FROM admin_users WHERE id = OLD.approved_by_user_id)
               ) THEN
                RAISE EXCEPTION 'Template approver cannot be changed directly';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_appointment_letter_template_approver_deletion_guard
        BEFORE UPDATE ON appointment_letter_templates
        FOR EACH ROW EXECUTE FUNCTION guard_appointment_letter_template_approver_deletion()
    """)


def downgrade() -> None:
    raise RuntimeError(
        "Appointment Letter audit protections cannot be downgraded; "
        "restore a verified backup in a write-free maintenance window."
    )
