"""HR: Send email. Announcements to many employees from a mailbox HR picks,
or a one-to-one message to an employee from the mailbox set for those in
Settings > Email. Emails are queued; the outbox job sends and retries them."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import require_hr
from app.models.email import CATEGORY_ANNOUNCEMENT, CATEGORY_HR_MESSAGE
from app.models.employee import Employee
from app.models.user import AdminUser
from app.schemas.email import ComposeOptions, PayslipEmailPerson, SendEmailRequest, SendEmailResult, SenderOption
from app.services import audit
from app.services.email import outbox, senders, template
from app.services.email.settings import can_send, email_settings, employee_email

router = APIRouter(prefix="/email", tags=["email"])

MAX_LISTED = 50


def _option(sender: Optional[senders.Sender]) -> Optional[SenderOption]:
    return SenderOption(id=sender.id, address=sender.address, name=sender.name) if sender else None


def _name(employee: Employee) -> str:
    return " ".join(p for p in (employee.first_name, employee.middle_name, employee.last_name) if p)


def _recipients(db: Session, payload: SendEmailRequest) -> list[Employee]:
    query = db.query(Employee)
    if payload.kind == "DIRECT" or payload.audience == "EMPLOYEES":
        ids = list(dict.fromkeys(payload.employee_ids))
        if not ids:
            raise HTTPException(status_code=400, detail="Choose who to send the email to.")
        if payload.kind == "DIRECT" and len(ids) != 1:
            raise HTTPException(status_code=400, detail="A one-to-one message goes to one employee.")
        rows = query.filter(Employee.id.in_(ids)).all()
        if len(rows) != len(ids):
            raise HTTPException(status_code=400, detail="Some of the chosen employees were not found.")
        return sorted(rows, key=lambda e: e.employee_code)
    query = query.filter(Employee.status == "Active")
    if payload.audience == "DEPARTMENT":
        if payload.department_id is None:
            raise HTTPException(status_code=400, detail="Choose the department.")
        query = query.filter(Employee.department_id == payload.department_id)
    elif payload.audience == "LOCATION":
        if payload.work_location_id is None:
            raise HTTPException(status_code=400, detail="Choose the location.")
        query = query.filter(Employee.work_location_id == payload.work_location_id)
    return query.order_by(Employee.employee_code).all()


def _sender(db: Session, settings, payload: SendEmailRequest) -> senders.Sender:
    if payload.kind == "DIRECT":
        if payload.sender_id is not None:
            raise HTTPException(status_code=400, detail="One-to-one messages always go from the mailbox set for "
                                                        "them in Settings > Email.")
        sender = senders.direct_sender(db, settings)
    else:
        try:
            sender = senders.announcement_sender(db, settings, payload.sender_id)
        except senders.SenderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
    if sender is None:
        raise HTTPException(status_code=409, detail="Set the from address in Settings > Email first.")
    return sender


@router.get("/compose-options", response_model=ComposeOptions)
def compose_options(db: Session = Depends(get_db)):
    settings = email_settings(db)
    main = senders.main_sender(settings)
    options = ([_option(main)] if main else []) + [_option(senders.as_sender(r)) for r in senders.listed(db)]
    return ComposeOptions(email_enabled=can_send(settings), senders=options,
                          direct_sender=_option(senders.direct_sender(db, settings)))


@router.post("/send", response_model=SendEmailResult)
def send_email(payload: SendEmailRequest, db: Session = Depends(get_db), user: AdminUser = Depends(require_hr)):
    settings = email_settings(db)
    sender = _sender(db, settings, payload)
    employees = _recipients(db, payload)
    with_email, without_email, seen = [], [], set()
    for employee in employees:
        address = employee_email(employee)
        if not address:
            without_email.append(employee)
        elif address.lower() not in seen:
            seen.add(address.lower())
            with_email.append((employee, address))
    result = dict(
        dry_run=payload.dry_run, recipients=len(with_email), queued=0, without_email_count=len(without_email),
        without_email=[PayslipEmailPerson(employee_id=e.id, employee_code=e.employee_code, employee_name=_name(e))
                       for e in without_email[:MAX_LISTED]],
        sender=_option(sender),
    )
    if payload.dry_run:
        return SendEmailResult(**result)
    if not can_send(settings):
        raise HTTPException(status_code=409, detail="Email is switched off. Turn on Send emails in Settings > Email.")
    if not with_email:
        raise HTTPException(status_code=400, detail="None of the chosen employees has an email address.")

    category = CATEGORY_HR_MESSAGE if payload.kind == "DIRECT" else CATEGORY_ANNOUNCEMENT
    paragraphs = [line.strip() for line in payload.body.splitlines() if line.strip()]
    extra = sender.address if sender.id is not None else None
    for employee, address in with_email:
        html, text = template.render(db, payload.subject, [f"Dear {employee.first_name},", *paragraphs],
                                     automated=False)
        outbox.queue(db, address, payload.subject, html, text, category=category, employee_id=employee.id,
                     created_by=user.id, sender_address=extra)
    kind = "a message" if payload.kind == "DIRECT" else "an announcement"
    audit.record(db, user, "email.send", entity_type="email",
                 employee_id=with_email[0][0].id if payload.kind == "DIRECT" else None,
                 summary=f"Queued {kind} from {sender.address} to {len(with_email)} employee(s)",
                 details={"kind": payload.kind, "audience": payload.audience, "sender": sender.address,
                          "recipients": len(with_email), "without_email": len(without_email),
                          "subject": payload.subject})
    db.commit()
    result["queued"] = len(with_email)
    return SendEmailResult(**result)
