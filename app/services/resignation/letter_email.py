"""Emails a published relieving / experience letter to the employee as a PDF
attachment, on the existing email outbox.

The address is the employee's own (Employee Master Card). The attachment is
the exact PDF stored on the published document. One message per document:
repeating the publish (or the HR "send email" action) never queues a second
one while one is queued or sent, and a failed one is retried instead of
duplicated. Publishing never depends on the email: nothing here raises.
"""
import logging
from typing import Optional

from sqlalchemy.orm import Session

from app.models.email import STATUS_FAILED, STATUS_QUEUED, STATUS_SENT, EmailMessage
from app.models.resignation import DOC_LABELS, DS_PUBLISHED, ResignationDocument, ResignationRequest
from app.models.user import AdminUser
from app.services.email import outbox, template
from app.services.email.settings import can_send, email_settings, employee_email
from app.services.notifications import guarded, notify_users
from app.services.reporting import employee_full_name

logger = logging.getLogger(__name__)

CATEGORY = "RESIGNATION_LETTER"
RELATED_TYPE = "resignation_document"
NOT_SENT = "NOT_SENT"
T_LETTER_EMAIL = "RESIGNATION_LETTER_EMAIL"


def _messages(db: Session, doc: ResignationDocument) -> list[EmailMessage]:
    return (db.query(EmailMessage)
            .filter(EmailMessage.category == CATEGORY, EmailMessage.related_type == RELATED_TYPE,
                    EmailMessage.related_id == str(doc.id))
            .order_by(EmailMessage.id).all())


def status(db: Session, doc: ResignationDocument) -> dict:
    """The latest delivery state of the document's email: QUEUED, SENT,
    FAILED, or NOT_SENT (never queued, e.g. no address or email is off)."""
    rows = _messages(db, doc)
    if not rows:
        return {"status": NOT_SENT, "to": None, "error": None}
    last = rows[-1]
    return {"status": last.status, "to": last.to_address, "error": last.last_error}


def _compose(db: Session, r: ResignationRequest, doc: ResignationDocument) -> tuple[str, str, str]:
    name = employee_full_name(r.employee) or r.employee.employee_code
    label = DOC_LABELS[doc.doc_type]
    subject = f"Your {label} \u2013 {name}"
    paragraphs = [
        f"Dear {name},",
        f"Your {label.lower()} has been successfully published by the HR team.",
        f"Please find your {label.lower()} attached to this email as a PDF document. "
        "You can download and save it for your records.",
        "Regards,",
        "HR Team",
    ]
    html, _ = template.render(db, subject, paragraphs)
    text = "\n\n".join(paragraphs[:3]) + "\n\n" + "\n".join(paragraphs[3:])
    return subject, html, text


def _warn(db: Session, r: ResignationRequest, doc: ResignationDocument, actor: Optional[AdminUser], reason: str) -> None:
    logger.warning("%s of %s not emailed: %s", doc.reference_no, r.employee.employee_code, reason)
    if actor is None:
        return
    with guarded(db, f"{T_LETTER_EMAIL} warning"):
        notify_users(db, [actor.id], T_LETTER_EMAIL, f"{DOC_LABELS[doc.doc_type]} was published but not emailed",
                     f"{doc.reference_no}: {reason} The letter stays published; use Send email on the document "
                     "once this is fixed.", f"/app/resignation/request/{r.id}")


def send(db: Session, r: ResignationRequest, doc: ResignationDocument, actor: Optional[AdminUser] = None) -> str:
    """Queues (or re-queues after a failure) the letter email. Returns the
    resulting state: QUEUED / SENT / FAILED (already there, nothing added) or
    NOT_SENT (nothing could be queued). No commit; never raises."""
    try:
        with db.begin_nested():
            return _queue(db, r, doc, actor)
    except Exception:  # noqa: BLE001 - the published letter must stand
        logger.exception("Letter email for %s could not be queued", doc.id)
        return NOT_SENT


def _queue(db: Session, r: ResignationRequest, doc: ResignationDocument, actor: Optional[AdminUser]) -> str:
    if doc.status != DS_PUBLISHED or not doc.pdf_data:
        return NOT_SENT
    rows = _messages(db, doc)
    for state in (STATUS_SENT, STATUS_QUEUED):
        if any(m.status == state for m in rows):
            return state
    if rows:  # only failed ones: retry the latest instead of adding another
        outbox.retry(rows[-1])
        return STATUS_QUEUED
    address = employee_email(r.employee)
    if not address:
        _warn(db, r, doc, actor, "the employee has no email address on the Employee Master Card.")
        return NOT_SENT
    if not can_send(email_settings(db)):
        _warn(db, r, doc, actor, "email is switched off or not configured (Settings > Email).")
        return NOT_SENT
    from app.services.resignation.documents import filename

    subject, html, text = _compose(db, r, doc)
    outbox.queue(db, address, subject, html, text, attachment_filename=filename(r, doc),
                 attachment_data=bytes(doc.pdf_data), category=CATEGORY, related_type=RELATED_TYPE,
                 related_id=doc.id, employee_id=r.employee_id, created_by=getattr(actor, "id", None))
    return STATUS_QUEUED
