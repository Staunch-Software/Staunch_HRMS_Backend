"""Create Microsoft Entra B2B guest invitations for employees.

Model: one row per employee in ``microsoft_guest_invitations`` holds the
employee -> guest identity mapping (``guest_object_id``). Each Graph call is an
*attempt* on that row, tracked by ``attempt_state`` and ``attempt_version``.

Workflow
--------
1. Reserve (employee row and invitation row locked, short transaction): check
   eligibility, move the row to attempt ``Creating`` with a new
   ``attempt_version`` and COMMIT. The commit releases the locks, so none is
   held during the Graph call. The database also allows at most one
   ``Creating`` row per employee (partial unique index), and every state change
   is an UPDATE guarded by the version and state that were read.
2. Call Microsoft Graph (no database locks).
3. Finish (invitation row locked): apply the result only if the row still has
   the version this attempt reserved and is still ``Creating``. An older
   attempt that finishes late finds a different version and is discarded. Rows
   are never deleted.

What Graph is NOT assumed to do
-------------------------------
Microsoft does not document that repeating ``POST /invitations`` for the same
email returns the same guest object ID. A returned ID is therefore compared
with the existing mapping and never silently replaces it. Resetting redemption
(``resetRedemption``) needs ``User.ReadWrite.All`` and an existing guest ID; it
is not used here.

Cases
-----
* new guest              no row (or no mapping yet) -> POST, store the IDs.
* resend needed          mapped + PendingAcceptance older than RESEND_AFTER ->
                         POST again; the returned ID must equal the mapped ID,
                         otherwise the attempt goes to NeedsReview and the old
                         mapping is kept untouched.
* already redeemed       mapped + Completed -> no Graph call; the employee just
                         signs in with Microsoft.
* outcome unknown        timeout / 5xx / unreadable reply / abandoned attempt ->
                         attempt ``Unknown``; blocked for UNKNOWN_RETRY_AFTER,
                         then one retry is allowed. An orphan guest from the
                         unknown attempt can never log in to HRMS because no
                         mapping holds its ID.
* in progress            fresh ``Creating`` -> nothing is sent.
* needs review           anything that cannot be reconciled safely (ID owned by
                         another record, ID differs from mapping, Graph says
                         Completed/Error for a new guest, personal email changed
                         after mapping) -> fail closed, no retry until a person
                         resolves it.

Nothing here reveals to the caller whether the email belongs to an employee,
and nothing logs email addresses, tokens or Graph response bodies.
"""
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.security import login_block_reason
from app.models.employee import Employee
from app.models.microsoft_guest_invitation import MicrosoftGuestInvitation
from app.models.user import ROLE_EMPLOYEE, AdminUser
from app.services.microsoft_graph import (
    GraphOutcomeUnknown,
    MicrosoftGraphError,
    create_guest_invitation,
)
from app.services.reporting import employee_full_name

logger = logging.getLogger(__name__)

# Mapping status (guest login accepts only PENDING and COMPLETED).
STATUS_CREATING = "Creating"
STATUS_PENDING = "PendingAcceptance"
STATUS_COMPLETED = "Completed"
STATUS_FAILED = "Failed"
STATUS_UNKNOWN = "Unknown"
STATUS_NEEDS_REVIEW = "NeedsReview"

# Attempt state.
ATTEMPT_CREATING = "Creating"
ATTEMPT_SUCCEEDED = "Succeeded"
ATTEMPT_FAILED = "Failed"
ATTEMPT_UNKNOWN = "Unknown"
ATTEMPT_NEEDS_REVIEW = "NeedsReview"

# A Creating attempt older than this is abandoned and becomes Unknown
# (the Graph timeout is 20 s).
CREATING_TIMEOUT = timedelta(minutes=5)
# After an Unknown outcome, wait this long before trying again.
UNKNOWN_RETRY_AFTER = timedelta(minutes=30)
# A pending invitation may be re-sent after this long (e.g. the email was lost).
RESEND_AFTER = timedelta(hours=1)

# Results returned by process_guest_invitation (the HTTP response never varies).
NOT_ELIGIBLE = "not_eligible"
IN_PROGRESS = "in_progress"
ALREADY_COMPLETED = "already_completed"
TOO_SOON = "too_soon"
NEEDS_REVIEW = "needs_review"
EMAIL_CHANGED = "email_changed"
LOST_RACE = "lost_race"
RESERVED = "reserved"
SENT = "sent"
FAILED = "failed"
UNKNOWN = "unknown"
SUPERSEDED = "superseded"
PERSIST_FAILED = "persist_failed"

_EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def is_valid_email(email: str) -> bool:
    return bool(_EMAIL_PATTERN.fullmatch(email))


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class _Reservation:
    record_id: int
    version: int
    employee_id: int
    email: str
    display_name: str


def _canonical_record(records: list) -> Optional[MicrosoftGuestInvitation]:
    """The row that owns the employee's guest mapping, else the newest row."""
    for record in records:
        if record.guest_object_id:
            return record
    return records[0] if records else None


def _guarded_update(db: Session, record, expected_state: str, **values) -> bool:
    """UPDATE ... WHERE attempt_version and attempt_state still match what was
    read. False means another writer got there first."""
    result = db.execute(
        update(MicrosoftGuestInvitation)
        .where(
            MicrosoftGuestInvitation.id == record.id,
            MicrosoftGuestInvitation.attempt_version == record.attempt_version,
            MicrosoftGuestInvitation.attempt_state == expected_state,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def _reserve_invitation(db: Session, email: str):
    """Stage 1. Returns ``(reservation, result)``; ``reservation`` is a
    committed ``Creating`` attempt, or None with the reason in ``result``."""
    try:
        employees = (
            db.query(Employee)
            .filter(func.lower(func.trim(Employee.personal_email)) == email)
            .with_for_update()
            .all()
        )
        if len(employees) != 1:
            return None, NOT_ELIGIBLE
        employee = employees[0]

        if (employee.status or "").strip().lower() != "active":
            return None, NOT_ELIGIBLE

        user = (
            db.query(AdminUser)
            .filter(
                AdminUser.employee_id == employee.id,
                AdminUser.role == ROLE_EMPLOYEE,
            )
            .first()
        )
        if user is None or not user.is_active or login_block_reason(user):
            return None, NOT_ELIGIBLE

        # Never replace an existing Microsoft identity with a guest identity.
        if user.microsoft_tenant_id or user.microsoft_object_id:
            return None, NOT_ELIGIBLE

        now = _now()
        records = (
            db.query(MicrosoftGuestInvitation)
            .filter(MicrosoftGuestInvitation.employee_id == employee.id)
            .order_by(MicrosoftGuestInvitation.id.desc())
            .with_for_update()
            .all()
        )
        record = _canonical_record(records)
        display_name = employee_full_name(employee)

        if record is None:
            record = MicrosoftGuestInvitation(
                employee_id=employee.id,
                admin_user_id=user.id,
                email=email,
                status=STATUS_CREATING,
                invited_at=now,
                attempt_state=ATTEMPT_CREATING,
                attempt_version=1,
                attempt_started_at=now,
            )
            db.add(record)
            db.flush()
            reservation = _Reservation(
                record.id, 1, employee.id, email, display_name
            )
            db.commit()
            return reservation, RESERVED

        mapped = bool(record.guest_object_id)
        state = record.attempt_state
        age = now - _aware(record.attempt_started_at or record.invited_at)
        abandoned = False

        def blocked(result: str):
            # An abandoned attempt that is marked Unknown must be saved even
            # though this request sends nothing.
            if abandoned:
                db.commit()
            return None, result

        if state == ATTEMPT_CREATING:
            if age < CREATING_TIMEOUT:
                return None, IN_PROGRESS
            # Abandoned (crash, or a result that could not be saved): the Graph
            # outcome is unknown. Record that, guarded by the same version, and
            # carry on in this transaction.
            changes = {
                "attempt_state": ATTEMPT_UNKNOWN,
                "last_error_code": "attempt_abandoned",
            }
            if not mapped:
                changes["status"] = STATUS_UNKNOWN
            if not _guarded_update(db, record, ATTEMPT_CREATING, **changes):
                db.rollback()
                return None, LOST_RACE
            abandoned = True
            state = ATTEMPT_UNKNOWN

        if state == ATTEMPT_NEEDS_REVIEW:
            return blocked(NEEDS_REVIEW)

        if state == ATTEMPT_UNKNOWN and age < UNKNOWN_RETRY_AFTER:
            return blocked(UNKNOWN)

        if mapped:
            if record.status == STATUS_COMPLETED:
                return blocked(ALREADY_COMPLETED)
            if record.status != STATUS_PENDING:
                return blocked(NEEDS_REVIEW)
            # The mapped guest was invited under this address. If HR changed the
            # personal email since, guest login already rejects that guest; a
            # new guest for the new address needs a person to replace the mapping.
            if (record.email or "").strip().lower() != email:
                return blocked(EMAIL_CHANGED)
            if now - _aware(record.invited_at) < RESEND_AFTER:
                return blocked(TOO_SOON)

        new_version = record.attempt_version + 1
        changes = {
            "attempt_version": new_version,
            "attempt_state": ATTEMPT_CREATING,
            "attempt_started_at": now,
            "last_error_code": None,
            "admin_user_id": user.id,
        }
        if not mapped:
            changes["status"] = STATUS_CREATING
            changes["email"] = email
        if not _guarded_update(db, record, state, **changes):
            db.rollback()
            return None, LOST_RACE

        reservation = _Reservation(
            record.id, new_version, employee.id, email, display_name
        )
        db.commit()
        return reservation, RESERVED
    except IntegrityError:
        # The database refused a second in-flight attempt: we lost a race.
        db.rollback()
        return None, LOST_RACE
    except Exception:
        db.rollback()
        raise
    finally:
        # Requests that end without a commit must release their row locks.
        db.rollback()


def _needs_review(record, mapped: bool, code: str) -> str:
    record.attempt_state = ATTEMPT_NEEDS_REVIEW
    record.last_error_code = code
    if not mapped:
        record.status = STATUS_NEEDS_REVIEW
    return NEEDS_REVIEW


def _finish_attempt(
    db: Session,
    reservation: _Reservation,
    kind: str,
    graph_result: Optional[dict] = None,
    error_code: Optional[str] = None,
) -> str:
    """Stage 3. ``kind`` is "success", "rejected" (definitely not created) or
    "unknown". Applied only if this attempt is still the current one."""
    record = (
        db.query(MicrosoftGuestInvitation)
        .filter(MicrosoftGuestInvitation.id == reservation.record_id)
        .with_for_update()
        .one_or_none()
    )
    if (
        record is None
        or record.attempt_version != reservation.version
        or record.attempt_state != ATTEMPT_CREATING
    ):
        logger.warning(
            "Discarded the result of guest invitation attempt %s.%s: "
            "it was superseded by a newer attempt.",
            reservation.record_id,
            reservation.version,
        )
        db.rollback()
        return SUPERSEDED

    mapped = bool(record.guest_object_id)

    if kind == "rejected":
        record.attempt_state = ATTEMPT_FAILED
        record.last_error_code = error_code
        if not mapped:
            record.status = STATUS_FAILED
        result = FAILED
    elif kind == "unknown":
        record.attempt_state = ATTEMPT_UNKNOWN
        record.last_error_code = error_code
        if not mapped:
            record.status = STATUS_UNKNOWN
        result = UNKNOWN
    else:
        result = _apply_success(db, record, mapped, graph_result)

    try:
        db.commit()
    except IntegrityError:
        # A concurrent writer recorded this guest or invitation ID first.
        db.rollback()
        record = (
            db.query(MicrosoftGuestInvitation)
            .filter(MicrosoftGuestInvitation.id == reservation.record_id)
            .with_for_update()
            .one()
        )
        if (
            record.attempt_version == reservation.version
            and record.attempt_state == ATTEMPT_CREATING
        ):
            result = _needs_review(record, bool(record.guest_object_id), "id_conflict")
            db.commit()
        else:
            db.rollback()
            result = SUPERSEDED
    return result


def _apply_success(db: Session, record, mapped: bool, graph_result: dict) -> str:
    guest_id = graph_result["guest_object_id"]
    invitation_id = graph_result["invitation_id"]
    graph_status = graph_result["status"]

    if graph_status == "Error":
        return _needs_review(record, mapped, "graph_status_error")

    if mapped and guest_id != record.guest_object_id:
        # Graph created or returned a different guest. Keep the valid mapping;
        # the new guest is not mapped, so it cannot log in to HRMS.
        logger.error(
            "Guest invitation record %s: Graph returned guest %s but the record "
            "is mapped to %s. Mapping kept; needs review.",
            record.id, guest_id, record.guest_object_id,
        )
        return _needs_review(record, mapped, "guest_id_mismatch")

    owner = (
        db.query(MicrosoftGuestInvitation.id)
        .filter(
            MicrosoftGuestInvitation.id != record.id,
            (MicrosoftGuestInvitation.guest_object_id == guest_id)
            | (MicrosoftGuestInvitation.invitation_id == invitation_id),
        )
        .first()
    )
    if owner is not None:
        logger.error(
            "Guest invitation record %s: guest %s or its invitation is already "
            "recorded on record %s. Needs review.",
            record.id, guest_id, owner[0],
        )
        return _needs_review(record, mapped, "id_owned_elsewhere")

    if mapped:
        record.invitation_id = invitation_id
        record.invited_at = _now()
        if record.status != STATUS_COMPLETED:
            record.status = STATUS_PENDING
        record.attempt_state = ATTEMPT_SUCCEEDED
        record.last_error_code = None
        return SENT

    record.invitation_id = invitation_id
    record.guest_object_id = guest_id
    record.invited_at = _now()
    if graph_status == "Completed":
        # Graph says this email is already a redeemed guest. We cannot prove it
        # is the right person's guest, so the ID is stored but not trusted.
        return _needs_review(record, False, "guest_already_redeemed")
    record.status = STATUS_PENDING
    record.attempt_state = ATTEMPT_SUCCEEDED
    record.last_error_code = None
    return SENT


def _persist(db: Session, *args, **kwargs) -> Optional[str]:
    """Run stage 3, retrying once on a database error."""
    for attempt in (1, 2):
        try:
            return _finish_attempt(db, *args, **kwargs)
        except SQLAlchemyError as exc:
            db.rollback()
            # Only the exception type: SQLAlchemy messages contain bound values.
            logger.error(
                "Could not save the Microsoft guest invitation result "
                "(attempt %s): %s",
                attempt,
                type(exc).__name__,
            )
    return None


def process_guest_invitation(db: Session, email: str) -> str:
    """Invite the employee with this personal email, if eligible.

    Raises ``SQLAlchemyError`` only when the reservation itself cannot be
    stored (nothing was sent). Everything else is handled internally; the HTTP
    response is the same generic message whatever the result.
    """
    reservation, result = _reserve_invitation(db, email)
    if reservation is None:
        return result

    graph_result = None
    try:
        graph_result = create_guest_invitation(
            email=reservation.email,
            display_name=reservation.display_name,
        )
        kind, code = "success", None
    except GraphOutcomeUnknown:
        kind, code = "unknown", "graph_outcome_unknown"
    except MicrosoftGraphError:
        kind, code = "rejected", "graph_rejected"
    except ValueError:
        kind, code = "rejected", "invalid_request"
    except Exception as exc:
        # Unexpected: assume the worst (Graph may have created the guest).
        logger.error(
            "Unexpected error during guest invitation attempt %s.%s: %s",
            reservation.record_id, reservation.version, type(exc).__name__,
        )
        kind, code = "unknown", "unexpected_error"

    saved = _persist(db, reservation, kind, graph_result, code)
    if saved is not None:
        return saved

    if graph_result is not None:
        # The guest may exist and the email may have been sent, but the mapping
        # could not be stored. The attempt stays 'Creating', becomes 'Unknown'
        # after CREATING_TIMEOUT, and these IDs allow a manual reconciliation.
        logger.error(
            "Guest invitation attempt %s.%s succeeded at Graph (invitation %s, "
            "guest %s) but could not be saved.",
            reservation.record_id, reservation.version,
            graph_result["invitation_id"], graph_result["guest_object_id"],
        )
    else:
        logger.error(
            "Guest invitation attempt %s.%s could not be recorded; it becomes "
            "'Unknown' after the timeout.",
            reservation.record_id, reservation.version,
        )
    return PERSIST_FAILED
