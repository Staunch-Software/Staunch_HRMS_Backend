"""Email delivery of a published Appointment Letter through the existing email outbox.

One EmailMessage row per version (related_type/related_id) is the idempotency record. The PDF is
not copied: the row carries an attachment_ref that is resolved when the outbox sends it, reading the
exact stored, checksum-verified PDF that HR published. A letter without a valid personal email gets a
SKIPPED row with the reason; HR can retry once the address is fixed.
"""
import logging
import re
from typing import Optional

from sqlalchemy.orm import Session

from app.models.appointment_letter import LETTER_PUBLISHED, AppointmentLetterVersion
from app.models.email import STATUS_FAILED, STATUS_QUEUED, STATUS_SKIPPED, EmailMessage
from app.models.employee import Employee
from app.models.user import AdminUser
from app.services import audit
from app.services.appointment_letter.storage import read_appointment_letter_pdf
from app.services.email import outbox, template
from app.services.email.payslips import PASSWORD_HINTS
from app.services.payroll_settings import payslip_settings
from app.services.payslip.data import pdf_password
from app.services.payslip.render import protect
from app.services.reporting import employee_full_name

logger = logging.getLogger(__name__)

CATEGORY = "APPOINTMENT_LETTER"
RELATED_TYPE = "appointment_letter_version"
REF_PREFIX = "appointment_letter"
NO_ADDRESS_REASON = "No valid personal email address is stored in Employee Master."
_ADDRESS = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]{2,}$")


class AppointmentLetterDeliveryError(ValueError):
    pass


def personal_email(employee: Optional[Employee]) -> Optional[str]:
    """The employee's personal email only (never the work address), if it looks valid."""
    value = ((employee.personal_email if employee else None) or "").strip()
    return value if len(value) <= 255 and _ADDRESS.match(value) else None


def _message(db: Session, version_id: int) -> Optional[EmailMessage]:
    return (db.query(EmailMessage)
            .filter(EmailMessage.related_type == RELATED_TYPE, EmailMessage.related_id == str(version_id),
                    EmailMessage.category == CATEGORY)
            .order_by(EmailMessage.id.desc()).first())


def subject(db: Session) -> str:
    company = (payslip_settings(db).company_name or "").strip()
    return f"Your Appointment Letter \u2013 {company}" if company else "Your Appointment Letter"


def _content(db: Session, employee: Employee) -> tuple[str, str]:
    name = employee_full_name(employee) or "there"
    settings = payslip_settings(db)
    hint = PASSWORD_HINTS.get(settings.pdf_password) if pdf_password(settings, employee) else None
    return template.render(
        db, "Your appointment letter",
        [f"Dear {name},",
         "Your appointment letter has been published. The final letter is attached to this email.",
         *([hint] if hint else []),
         "It is also available in the Employee Self-Service Portal."],
        link="/portal/appointment-letters", link_label="Open My Appointment Letters",
    )


def queue_published_email(db: Session, version: AppointmentLetterVersion,
                          actor: Optional[AdminUser] = None) -> EmailMessage:
    """Idempotent: returns the existing delivery record when there is one. Never commits."""
    if version.status != LETTER_PUBLISHED:
        raise AppointmentLetterDeliveryError("Only a published Appointment Letter can be emailed.")
    existing = _message(db, version.id)
    if existing is not None:
        return existing
    employee = version.letter.employee
    address = personal_email(employee)
    html, text = _content(db, employee)
    message = outbox.queue(
        db, address or "", subject(db), html, text, attachment_ref=f"{REF_PREFIX}:{version.id}",
        category=CATEGORY, related_type=RELATED_TYPE, related_id=version.id,
        employee_id=employee.id, created_by=actor.id if actor else None,
    )
    if address is None:
        message.status = STATUS_SKIPPED
        message.last_error = NO_ADDRESS_REASON
    db.flush()
    audit.record(
        db, actor, "appointment_letter.email_skipped" if address is None else "appointment_letter.email_queued",
        entity_type="appointment_letter_version", entity_id=version.id, employee_id=employee.id,
        summary=f"Appointment Letter version {version.version_number}: "
                + ("email skipped (no personal email)" if address is None else "email queued"),
    )
    return message


def on_published(db: Session, version: AppointmentLetterVersion, actor: AdminUser) -> None:
    """Never raises: an email problem must not undo the publication."""
    try:
        with db.begin_nested():
            queue_published_email(db, version, actor)
    except Exception:  # noqa: BLE001
        logger.exception("Appointment Letter %s email was not queued", version.id)


def retry(db: Session, version: AppointmentLetterVersion, actor: AdminUser) -> EmailMessage:
    """Re-queues a FAILED or SKIPPED delivery (re-reading the current personal email). Never commits."""
    if version.status != LETTER_PUBLISHED:
        raise AppointmentLetterDeliveryError("Only a published Appointment Letter can be emailed.")
    message = _message(db, version.id)
    if message is None:
        return queue_published_email(db, version, actor)
    if message.status not in (STATUS_FAILED, STATUS_SKIPPED):
        raise AppointmentLetterDeliveryError(f"The email is already {message.status.lower()}; nothing to retry.")
    address = personal_email(version.letter.employee)
    if address is None:
        message.status = STATUS_SKIPPED
        message.last_error = NO_ADDRESS_REASON
        raise AppointmentLetterDeliveryError(NO_ADDRESS_REASON + " Add it first, then retry.")
    message.to_address = address
    outbox.retry(message)
    audit.record(
        db, actor, "appointment_letter.email_retried", entity_type="appointment_letter_version",
        entity_id=version.id, employee_id=version.letter.employee_id,
        summary=f"Appointment Letter version {version.version_number}: email retry queued",
    )
    return message


def status(db: Session, version: AppointmentLetterVersion) -> dict:
    """HR view of the delivery. `status` is NOT_APPLICABLE until the letter is published."""
    if version.status != LETTER_PUBLISHED:
        return {"status": "NOT_APPLICABLE"}
    message = _message(db, version.id)
    if message is None:
        return {"status": "NOT_QUEUED", "reason": "No email has been queued for this letter.", "can_retry": True}
    return {
        "status": message.status, "to_address": message.to_address or None, "queued_at": message.created_at,
        "sent_at": message.sent_at, "attempts": message.attempts,
        "reason": message.last_error if message.status in (STATUS_FAILED, STATUS_SKIPPED, STATUS_QUEUED) else None,
        "can_retry": message.status in (STATUS_FAILED, STATUS_SKIPPED),
    }


def resolve_attachment(db: Session, ref: str) -> tuple[str, bytes]:
    """The exact published PDF, read through the checksum-verifying storage layer."""
    kind, version_id = ref.split(":")
    version = db.get(AppointmentLetterVersion, int(version_id)) if kind == REF_PREFIX else None
    if version is None or version.status != LETTER_PUBLISHED:
        raise ValueError("The published Appointment Letter is no longer available.")
    # Emailed copies use the same PDF password rule as payslips (Payslip Settings).
    pdf = protect(read_appointment_letter_pdf(db, version), pdf_password(payslip_settings(db), version.letter.employee))
    return version.pdf_filename or f"appointment-letter-{version.id}.pdf", pdf
