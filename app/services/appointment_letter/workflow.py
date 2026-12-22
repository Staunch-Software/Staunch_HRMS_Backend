"""Transactional decisions for the exact submitted Appointment Letter PDF."""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.appointment_letter import (
    LETTER_APPROVED,
    LETTER_PENDING_HR,
    LETTER_PENDING_MANAGER,
    LETTER_PUBLISHED,
    LETTER_REJECTED,
    AppointmentLetterEvent,
    AppointmentLetterVersion,
)
from app.models.notification import Notification
from app.models.user import ROLE_HR, AdminUser
from app.services import audit
from app.services.appointment_letter import delivery
from app.services.appointment_letter.storage import read_appointment_letter_pdf
from app.services.approval_settings import maker_checker_enabled
from app.services.notifications import user_id_for_employee


class AppointmentLetterWorkflowError(ValueError):
    """A decision is unauthorized or incompatible with the version state."""


def _lock_version(db: Session, version_id: int) -> AppointmentLetterVersion:
    with db.no_autoflush:
        version = (
            db.query(AppointmentLetterVersion)
            .filter(AppointmentLetterVersion.id == version_id)
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )
    if version is None:
        raise AppointmentLetterWorkflowError("Appointment Letter version not found.")
    return version


def _active_user(actor: AdminUser) -> None:
    if actor.id is None or not actor.is_active:
        raise AppointmentLetterWorkflowError("An active account is required.")


def _hr(actor: AdminUser) -> None:
    _active_user(actor)
    if actor.role != ROLE_HR:
        raise AppointmentLetterWorkflowError("HR access is required.")


def _decision_comment(approve: bool, comment: str | None) -> str | None:
    if comment is not None and not isinstance(comment, str):
        raise AppointmentLetterWorkflowError("The decision comment must be text.")
    value = comment.strip() if comment else None
    if value and len(value) > 1000:
        raise AppointmentLetterWorkflowError("The decision comment is too long.")
    if not approve and not value:
        raise AppointmentLetterWorkflowError("A rejection reason is required.")
    return value


def _record_transition(
    db: Session, actor: AdminUser, version: AppointmentLetterVersion,
    previous_status: str, action: str, comment: str | None = None,
    idempotency_key: str | None = None,
) -> None:
    db.add(AppointmentLetterEvent(
        version_id=version.id, actor_user_id=actor.id, actor_username=actor.username,
        action=action, from_status=previous_status, to_status=version.status,
        comment=comment, idempotency_key=idempotency_key,
    ))
    audit.record(
        db, actor, f"appointment_letter.{action.lower()}",
        entity_type="appointment_letter_version", entity_id=version.id,
        employee_id=version.letter.employee_id,
        summary=f"Appointment Letter version {version.version_number}: {action.lower().replace('_', ' ')}",
    )
    db.flush()


def manager_decision(
    db: Session, version_id: int, actor: AdminUser, approve: bool,
    comment: str | None = None,
) -> AppointmentLetterVersion:
    _active_user(actor)
    if type(approve) is not bool:
        raise AppointmentLetterWorkflowError("A manager decision is required.")
    comment = _decision_comment(approve, comment)
    version = _lock_version(db, version_id)
    if actor.employee_id is None or actor.employee_id != version.assigned_manager_employee_id:
        raise AppointmentLetterWorkflowError("This version is not assigned to this manager.")
    if actor.employee_id == version.letter.employee_id:
        raise AppointmentLetterWorkflowError("A manager cannot decide their own Appointment Letter.")
    if version.status != LETTER_PENDING_MANAGER:
        raise AppointmentLetterWorkflowError("This version is not pending manager approval.")
    if approve:
        read_appointment_letter_pdf(db, version)
    version.manager_action_by_user_id = actor.id
    version.manager_action_at = datetime.now(timezone.utc)
    version.manager_comment = comment
    version.status = LETTER_PENDING_HR if approve else LETTER_REJECTED
    _record_transition(
        db, actor, version, LETTER_PENDING_MANAGER,
        "MANAGER_APPROVED" if approve else "MANAGER_REJECTED", comment,
    )
    return version


def _check_hr_approver(db: Session, version: AppointmentLetterVersion, actor: AdminUser) -> None:
    """Nobody approves their own letter. With two-person approval on (Settings > Approval Workflow),
    the HR person who drafted or submitted the letter cannot approve it either."""
    if actor.employee_id is not None and actor.employee_id == version.letter.employee_id:
        raise AppointmentLetterWorkflowError("Another HR person must approve your own Appointment Letter.")
    if not maker_checker_enabled(db):
        return
    makers = {version.created_by_user_id}
    makers.update(db.scalars(select(AppointmentLetterEvent.actor_user_id).where(
        AppointmentLetterEvent.version_id == version.id, AppointmentLetterEvent.action == "SUBMITTED")))
    if actor.id in makers:
        raise AppointmentLetterWorkflowError(
            "Two-person approval is on: a different HR person must approve a letter you drafted or submitted.")


def hr_decision(
    db: Session, version_id: int, actor: AdminUser, approve: bool,
    comment: str | None = None,
) -> AppointmentLetterVersion:
    _hr(actor)
    if type(approve) is not bool:
        raise AppointmentLetterWorkflowError("An HR decision is required.")
    comment = _decision_comment(approve, comment)
    version = _lock_version(db, version_id)
    if version.status != LETTER_PENDING_HR:
        raise AppointmentLetterWorkflowError("This version is not pending HR approval.")
    if approve:
        _check_hr_approver(db, version, actor)
        read_appointment_letter_pdf(db, version)
    version.hr_action_by_user_id = actor.id
    version.hr_action_at = datetime.now(timezone.utc)
    version.hr_comment = comment
    version.status = LETTER_APPROVED if approve else LETTER_REJECTED
    _record_transition(
        db, actor, version, LETTER_PENDING_HR,
        "HR_APPROVED" if approve else "HR_REJECTED", comment,
    )
    return version


def publish(db: Session, version_id: int, actor: AdminUser) -> AppointmentLetterVersion:
    _hr(actor)
    version = _lock_version(db, version_id)
    key = f"appointment-letter:published:{version.id}"
    if version.status == LETTER_PUBLISHED:
        event = db.execute(select(AppointmentLetterEvent.id).where(
            AppointmentLetterEvent.idempotency_key == key,
            AppointmentLetterEvent.version_id == version.id,
        )).scalar_one_or_none()
        if event is None:
            raise AppointmentLetterWorkflowError("Publication history requires investigation.")
        read_appointment_letter_pdf(db, version)
        return version
    if version.status != LETTER_APPROVED:
        raise AppointmentLetterWorkflowError("Only an approved version can be published.")
    read_appointment_letter_pdf(db, version)
    employee_user_id = user_id_for_employee(db, version.letter.employee_id)
    if employee_user_id is None:
        raise AppointmentLetterWorkflowError(
            "The employee needs an active login before publication can be notified."
        )
    version.published_by_user_id = actor.id
    version.published_at = datetime.now(timezone.utc)
    version.status = LETTER_PUBLISHED
    db.add(Notification(
        user_id=employee_user_id, type="APPOINTMENT_LETTER_PUBLISHED",
        title="Your appointment letter is available",
        message="Your appointment letter has been published.",
    ))
    _record_transition(db, actor, version, LETTER_APPROVED, "PUBLISHED", idempotency_key=key)
    delivery.on_published(db, version, actor)
    return version
