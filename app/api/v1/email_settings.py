"""HR: Settings > Email (SMTP, event switches, test email) and the outbox
(recent messages, failures, retry). The SMTP password is write-only."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.tenancy import public_base_url
from app.core.db import get_db
from app.core.security import require_hr
from app.models.email import MESSAGE_STATUSES, STATUS_FAILED, EmailMessage
from app.models.user import AdminUser
from app.schemas.email import (
    EmailMessageList,
    EmailMessageRead,
    EmailSettingsFields,
    EmailSettingsRead,
    EmailSettingsUpdate,
    QueuedResult,
    RetryResult,
    SendEmailRequest,
    SenderOptions,
    TestEmailRequest,
    TestEmailResult,
)
from app.services import audit
from app.services.email import outbox, senders, template
from app.services.email.settings import ensure_email_settings

router = APIRouter(tags=["email"])

AUDITED_FIELDS = list(EmailSettingsFields.model_fields)


def _read(row) -> EmailSettingsRead:
    data = EmailSettingsFields.model_validate(
        {k: getattr(row, k) for k in EmailSettingsFields.model_fields}).model_dump()
    return EmailSettingsRead(
        **data, has_password=bool(row.password), app_base_url=public_base_url(),
        last_manager_reminder_on=row.last_manager_reminder_on.isoformat() if row.last_manager_reminder_on else None,
        last_hr_summary_on=row.last_hr_summary_on.isoformat() if row.last_hr_summary_on else None,
        updated_at=row.updated_at,
    )


def _message_read(message: EmailMessage) -> EmailMessageRead:
    data = EmailMessageRead.model_validate(message, from_attributes=True)
    data.has_attachment = bool(message.attachment_ref or message.attachment_data is not None)
    return data


@router.get("/settings/email", response_model=EmailSettingsRead)
def get_email_settings(db: Session = Depends(get_db)):
    row = ensure_email_settings(db)
    db.commit()
    return _read(row)


@router.put("/settings/email", response_model=EmailSettingsRead)
def update_email_settings(payload: EmailSettingsUpdate, db: Session = Depends(get_db),
                          user: AdminUser = Depends(require_hr)):
    row = ensure_email_settings(db)
    before = {k: getattr(row, k) for k in AUDITED_FIELDS}
    values = payload.model_dump(exclude={"password"})
    if values["enabled"] and not (values["from_address"] or values["username"]):
        raise HTTPException(status_code=400, detail="Enter the from address (or username) before turning email on.")
    for key, value in values.items():
        setattr(row, key, value)
    details = audit.changes(before, values, AUDITED_FIELDS)
    if payload.password is not None:
        row.password = payload.password or None
        details["password"] = {"from": None, "to": "changed" if payload.password else "cleared"}
    row.updated_by = user.id
    if details:
        audit.record(db, user, "email_settings.update", entity_type="email_settings", entity_id=row.id,
                     summary=f"Updated email settings ({', '.join(sorted(details))})", details=details)
    db.commit()
    db.refresh(row)
    return _read(row)


@router.post("/settings/email/test", response_model=TestEmailResult)
def send_test_email(payload: TestEmailRequest, db: Session = Depends(get_db), user: AdminUser = Depends(require_hr)):
    try:
        senders.resolve_sender(senders.CATEGORY_TEST, payload.sender)
    except senders.SenderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    audit.record(db, user, "email_settings.test", entity_type="email_settings",
                 summary=f"Sent a test email to {payload.to}")
    try:
        message = outbox.send_test(db, payload.to, user.id, payload.sender)
    except outbox.SendError as exc:
        return TestEmailResult(ok=False, message=str(exc))
    return TestEmailResult(ok=True, message=f"Test email sent to {payload.to}.", message_id=message.id)


@router.get("/email/senders", response_model=SenderOptions)
def get_senders(user: AdminUser = Depends(require_hr)):
    return SenderOptions(senders=senders.sender_options(), direct_sender=senders.HR_PERSONAL,
                         system_sender=senders.HR_DEPARTMENT)


@router.post("/email/send", response_model=QueuedResult)
def send_hr_email(payload: SendEmailRequest, db: Session = Depends(get_db), user: AdminUser = Depends(require_hr)):
    """Queues an HR announcement (HR picks either sender) or an individual HR
    message (always Gurunathan's mailbox). The outbox sends and retries it."""
    announcement = payload.kind == "ANNOUNCEMENT"
    category = senders.CATEGORY_ANNOUNCEMENT if announcement else senders.CATEGORY_DIRECT
    try:
        sender = senders.resolve_sender(category, payload.sender)
    except senders.SenderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not announcement and len(payload.to) > 1:
        raise HTTPException(status_code=400, detail="An individual message goes to one person.")
    recipients = list(dict.fromkeys(str(a).strip().lower() for a in payload.to))
    paragraphs = [p.strip() for p in payload.body.split("\n") if p.strip()]
    html, text = template.render(db, payload.subject.strip(), paragraphs)
    for address in recipients:
        outbox.queue(db, address, payload.subject.strip(), html, text, category=category, created_by=user.id,
                     sender=sender)
    audit.record(db, user, "email.send", entity_type="email",
                 summary=f"Queued {payload.kind.lower()} email from {sender} to {len(recipients)} recipient(s)",
                 details={"sender": sender, "recipients": len(recipients), "subject": payload.subject.strip()})
    db.commit()
    return QueuedResult(queued=len(recipients), sender=sender)


@router.get("/email-messages", response_model=EmailMessageList)
def list_email_messages(
    status: Optional[str] = Query(None, pattern="^(QUEUED|SENT|FAILED)$"),
    category: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    query = db.query(EmailMessage).filter(EmailMessage.category.is_distinct_from("recruitment"))
    if status:
        query = query.filter(EmailMessage.status == status)
    if category:
        query = query.filter(EmailMessage.category == category)
    if search:
        like = f"%{search.strip().lower()}%"
        query = query.filter(func.lower(EmailMessage.to_address).like(like) | func.lower(EmailMessage.subject).like(like))
    total = query.count()
    rows = query.order_by(EmailMessage.id.desc()).offset(offset).limit(limit).all()
    counts = dict(db.query(EmailMessage.status, func.count(EmailMessage.id)).filter(
        EmailMessage.category.is_distinct_from("recruitment")).group_by(EmailMessage.status).all())
    return EmailMessageList(items=[_message_read(m) for m in rows], total=total,
                            counts={s: counts.get(s, 0) for s in MESSAGE_STATUSES})


@router.post("/email-messages/{message_id}/retry", response_model=EmailMessageRead)
def retry_email_message(message_id: int, db: Session = Depends(get_db), user: AdminUser = Depends(require_hr)):
    message = db.get(EmailMessage, message_id)
    if message is None or message.category == "recruitment":
        raise HTTPException(status_code=404, detail="Email not found")
    if message.status != STATUS_FAILED:
        raise HTTPException(status_code=409, detail="Only a failed email can be retried.")
    outbox.retry(message)
    db.commit()
    db.refresh(message)
    return _message_read(message)


@router.post("/email-messages/retry-failed", response_model=RetryResult)
def retry_failed_email(db: Session = Depends(get_db), user: AdminUser = Depends(require_hr)):
    rows = db.query(EmailMessage).filter(EmailMessage.status == STATUS_FAILED,
        EmailMessage.category.is_distinct_from("recruitment")).all()
    for message in rows:
        outbox.retry(message)
    db.commit()
    return RetryResult(retried=len(rows))

