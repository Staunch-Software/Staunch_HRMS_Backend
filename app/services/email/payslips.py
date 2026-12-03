"""Payslip emails: one message per released, Included employee with their
password-protected PDF. The PDF is rendered when the message is sent
(attachment_ref), never stored."""
import logging
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from app.models.email import STATUS_FAILED, STATUS_QUEUED, STATUS_SENT, EmailMessage
from app.models.employee import Employee
from app.models.payroll_run import PayrollRun, PayrollRunLineItem
from app.services.email import template
from app.services.email.outbox import queue
from app.services.email.settings import can_send, email_settings, employee_email
from app.services.payroll_settings import payslip_settings
from app.services.payslip.data import build_payslip, pdf_password, released_statuses
from app.services.payslip.render import logo_data_uri, payslip_filename, render_pdf
from app.services.reporting import employee_full_name

logger = logging.getLogger(__name__)

REF_PREFIX = "payslip"
CATEGORY = "PAYSLIP"
RELATED_TYPE = "payroll_run"
PASSWORD_HINTS = {
    "PAN": "The PDF is password protected: open it with your PAN in capital letters.",
    "DOB": "The PDF is password protected: open it with your date of birth as DDMMYYYY (for example 05031990).",
}


class PayslipEmailError(ValueError):
    pass


def is_released(db: Session, run: PayrollRun) -> bool:
    return run.status in released_statuses(payslip_settings(db))


def _targets(db: Session, run: PayrollRun, employee_ids: Optional[Iterable[int]]):
    query = (db.query(PayrollRunLineItem, Employee)
             .join(Employee, Employee.id == PayrollRunLineItem.employee_id)
             .filter(PayrollRunLineItem.payroll_run_id == run.id, PayrollRunLineItem.status == "Included"))
    if employee_ids is not None:
        query = query.filter(PayrollRunLineItem.employee_id.in_(list(employee_ids)))
    return query.order_by(Employee.employee_code).all()


def _status_by_employee(db: Session, run: PayrollRun) -> dict[int, str]:
    rows = (db.query(EmailMessage.employee_id, EmailMessage.status)
            .filter(EmailMessage.related_type == RELATED_TYPE, EmailMessage.related_id == str(run.id),
                    EmailMessage.category == CATEGORY)
            .order_by(EmailMessage.id).all())
    return {employee_id: status for employee_id, status in rows}


def _person(employee: Employee) -> dict:
    return {"employee_id": employee.id, "employee_code": employee.employee_code,
            "employee_name": employee_full_name(employee)}


def summary(db: Session, run: PayrollRun) -> dict:
    """Who would get an email, who has no address, and earlier sends."""
    last = _status_by_employee(db, run)
    targets = _targets(db, run, None)
    without = [_person(e) for _, e in targets if not employee_email(e)]
    return {
        "run_id": run.id, "released": is_released(db, run), "email_enabled": bool(email_settings(db).enabled),
        "total": len(targets), "with_email": len(targets) - len(without), "without_email": without,
        "queued": sum(1 for s in last.values() if s == STATUS_QUEUED),
        "sent": sum(1 for s in last.values() if s == STATUS_SENT),
        "failed": sum(1 for s in last.values() if s == STATUS_FAILED),
    }


def _content(db: Session, run: PayrollRun, employee: Employee, settings) -> tuple[str, str, str]:
    month = run.period_end.strftime("%B %Y")
    paragraphs = [f"Hi {employee.first_name},", f"Your payslip for {month} is attached."]
    hint = PASSWORD_HINTS.get(settings.pdf_password) if pdf_password(settings, employee) else None
    if hint:
        paragraphs.append(hint)
    paragraphs.append("You can also download it any time from My Payslips in the employee portal.")
    html, text = template.render(db, f"Your payslip for {month}", paragraphs, link="/portal/payslips",
                                 link_label="Open My Payslips")
    return f"Payslip for {month}", html, text


def queue_payslip_emails(db: Session, run: PayrollRun, employee_ids: Optional[Iterable[int]] = None,
                         actor_id: Optional[int] = None, skip_existing: bool = False) -> dict:
    """Queues one email per Included employee (all, or `employee_ids`) who
    has an address. A queued message for the same run and employee is never
    duplicated; `skip_existing` also skips anyone already sent one. No commit."""
    if not can_send(email_settings(db)):
        raise PayslipEmailError("Email is switched off or not configured (Settings > Email).")
    if not is_released(db, run):
        raise PayslipEmailError(f"Payslips of this run are not released yet (status {run.status}).")
    settings = payslip_settings(db)
    last = _status_by_employee(db, run)
    queued, without, skipped = 0, [], 0
    for item, employee in _targets(db, run, employee_ids):
        address = employee_email(employee)
        if not address:
            without.append(_person(employee))
            continue
        previous = last.get(employee.id)
        if previous == STATUS_QUEUED or (skip_existing and previous is not None):
            skipped += 1
            continue
        subject, html, text = _content(db, run, employee, settings)
        queue(db, address, subject, html, text, attachment_ref=f"{REF_PREFIX}:{run.id}:{employee.id}",
              attachment_filename=None, category=CATEGORY, related_type=RELATED_TYPE, related_id=run.id,
              employee_id=employee.id, created_by=actor_id)
        queued += 1
    return {"queued": queued, "skipped": skipped, "without_email": without}


def on_run_status_changed(db: Session, run: PayrollRun, actor_id: Optional[int] = None) -> int:
    """Auto-queue on release (Settings > Email). Never raises: the run's
    own status change must not fail because of email."""
    try:
        with db.begin_nested():
            settings = email_settings(db)
            if not (can_send(settings) and settings.payslip_on_release and is_released(db, run)):
                return 0
            return queue_payslip_emails(db, run, actor_id=actor_id, skip_existing=True)["queued"]
    except Exception:  # noqa: BLE001
        logger.exception("Payslip emails for run %s were not queued", run.id)
        return 0


def resolve_attachment(db: Session, ref: str) -> tuple[str, bytes]:
    kind, run_id, employee_id = ref.split(":")
    if kind != REF_PREFIX:
        raise ValueError(f"Unknown attachment reference {kind!r}")
    run = db.get(PayrollRun, int(run_id))
    employee = db.get(Employee, int(employee_id))
    item = db.query(PayrollRunLineItem).filter(
        PayrollRunLineItem.payroll_run_id == int(run_id), PayrollRunLineItem.employee_id == int(employee_id),
        PayrollRunLineItem.status == "Included",
    ).first()
    if run is None or employee is None or item is None:
        raise ValueError("The payslip no longer exists.")
    settings = payslip_settings(db)
    payslip = build_payslip(db, run, item, settings, logo_data_uri(settings))
    return payslip_filename(payslip), render_pdf(payslip, settings.template, pdf_password(settings, employee))
