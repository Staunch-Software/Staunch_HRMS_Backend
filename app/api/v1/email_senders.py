"""HR: Settings > Email > Sender mailboxes. The extra mailboxes this customer
may send from, which one is used for one-to-one HR messages, and a test
email per mailbox."""
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import require_hr
from app.core.tenancy import integration_settings
from app.models.email import MAX_SENDERS, STATUS_QUEUED, EmailMessage, EmailSender
from app.models.user import AdminUser
from app.schemas.email import MainSender, SenderFields, SenderList, SenderRead, TestEmailRequest, TestEmailResult
from app.services import audit
from app.services.email import outbox, senders
from app.services.email.settings import email_settings

router = APIRouter(prefix="/settings/email/senders", tags=["email"])

AUDITED = ("address", "display_name", "use_for_direct")


def _queued(db: Session) -> dict[str, int]:
    return dict(db.query(EmailMessage.sender_address, func.count(EmailMessage.id))
                .filter(EmailMessage.status == STATUS_QUEUED, EmailMessage.sender_address.isnot(None))
                .group_by(EmailMessage.sender_address).all())


def _get(db: Session, sender_id: int) -> EmailSender:
    row = db.get(EmailSender, sender_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Sender mailbox not found")
    return row


def _apply(db: Session, row: EmailSender, payload: SenderFields) -> None:
    address = senders.normalize(payload.address)
    if senders.is_main(email_settings(db), address):
        raise HTTPException(status_code=400, detail="This is already the main mailbox in the settings above.")
    clash = senders.find(db, address)
    if clash is not None and clash.id != row.id:
        raise HTTPException(status_code=409, detail="This mailbox is already in the list.")
    if row.id is not None and address != row.address and _queued(db).get(row.address):
        raise HTTPException(status_code=409, detail="Emails are still waiting to go from this mailbox. "
                                                    "Change the address once they are sent.")
    row.address, row.display_name, row.use_for_direct = address, payload.display_name, payload.use_for_direct
    if payload.use_for_direct:
        db.query(EmailSender).filter(EmailSender.use_for_direct.is_(True), EmailSender.address != address
                                     ).update({EmailSender.use_for_direct: False}, synchronize_session=False)


def _list(db: Session) -> SenderList:
    settings = email_settings(db)
    main = senders.main_sender(settings)
    queued = _queued(db)
    return SenderList(
        main=MainSender(address=main.address, name=main.name) if main else None,
        senders=[SenderRead(id=r.id, address=r.address, display_name=r.display_name,
                            use_for_direct=r.use_for_direct, queued=queued.get(r.address, 0))
                 for r in senders.listed(db)],
        auth_mode=integration_settings(db).EMAIL_SMTP_AUTH_MODE.strip().upper() or "PASSWORD",
        max_senders=MAX_SENDERS,
    )


@router.get("", response_model=SenderList)
def list_senders(db: Session = Depends(get_db)):
    return _list(db)


@router.post("", response_model=SenderList, status_code=201)
def add_sender(payload: SenderFields, db: Session = Depends(get_db), user: AdminUser = Depends(require_hr)):
    if db.query(EmailSender).count() >= MAX_SENDERS:
        raise HTTPException(status_code=400, detail=f"Up to {MAX_SENDERS} sender mailboxes can be added.")
    row = EmailSender(created_by=user.id)
    _apply(db, row, payload)
    db.add(row)
    db.flush()
    audit.record(db, user, "email_sender.create", entity_type="email_sender", entity_id=row.id,
                 summary=f"Added sender mailbox {row.address}",
                 details={k: getattr(row, k) for k in AUDITED})
    db.commit()
    return _list(db)


@router.put("/{sender_id}", response_model=SenderList)
def update_sender(sender_id: int, payload: SenderFields, db: Session = Depends(get_db),
                  user: AdminUser = Depends(require_hr)):
    row = _get(db, sender_id)
    before = {k: getattr(row, k) for k in AUDITED}
    _apply(db, row, payload)
    details = audit.changes(before, {k: getattr(row, k) for k in AUDITED}, AUDITED)
    if details:
        audit.record(db, user, "email_sender.update", entity_type="email_sender", entity_id=row.id,
                     summary=f"Updated sender mailbox {row.address}", details=details)
    db.commit()
    return _list(db)


@router.delete("/{sender_id}", status_code=204)
def delete_sender(sender_id: int, db: Session = Depends(get_db), user: AdminUser = Depends(require_hr)):
    row = _get(db, sender_id)
    waiting = _queued(db).get(row.address, 0)
    if waiting:
        raise HTTPException(status_code=409, detail=f"{waiting} email(s) are still waiting to go from this "
                                                    "mailbox. Remove it once they are sent.")
    audit.record(db, user, "email_sender.delete", entity_type="email_sender", entity_id=row.id,
                 summary=f"Removed sender mailbox {row.address}",
                 details={k: getattr(row, k) for k in AUDITED})
    db.delete(row)
    db.commit()
    return Response(status_code=204)


@router.post("/{sender_id}/test", response_model=TestEmailResult)
def test_sender(sender_id: int, payload: TestEmailRequest, db: Session = Depends(get_db),
                user: AdminUser = Depends(require_hr)):
    row = _get(db, sender_id)
    audit.record(db, user, "email_sender.test", entity_type="email_sender", entity_id=row.id,
                 summary=f"Sent a test email from {row.address} to {payload.to}")
    try:
        message = outbox.send_test(db, payload.to, user.id, senders.as_sender(row))
    except outbox.SendError as exc:
        return TestEmailResult(ok=False, message=str(exc))
    return TestEmailResult(ok=True, message=f"Test email sent from {row.address} to {payload.to}.",
                           message_id=message.id)
