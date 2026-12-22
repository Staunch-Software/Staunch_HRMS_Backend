"""In-app notifications and queued emails of the bank change workflow, on the
existing notification and email services. Every hook is guarded: a failure is
logged and never undoes the workflow step, and the email is guarded on its
own so a failed email never drops the in-app notification.

Emails go to the employee's registered personal email (the work email only
when no personal one is stored) and show only the masked account number.
They are queued in the outbox inside the workflow's transaction and
delivered by the email job after it commits, with the outbox's own retries.
"""
import logging
from typing import Optional

from sqlalchemy.orm import Session

from app.models.bank_change import BankChangeRequest
from app.models.employee import Employee
from app.models.user import AdminUser
from app.services.bank_change.serialize import EMAIL_RELATED_TYPE, mask_account
from app.services.email import template
from app.services.email.outbox import queue
from app.services.email.settings import can_send, email_settings
from app.services.notifications import guarded, hr_user_ids, notify_users, user_id_for_employee
from app.services.reporting import employee_full_name

logger = logging.getLogger(__name__)

T_SUBMITTED = "BANK_CHANGE_SUBMITTED"
T_APPROVED = "BANK_CHANGE_APPROVED"
T_REJECTED = "BANK_CHANGE_REJECTED"

APPROVED_TITLE = "Bank Change Request Approved"
APPROVED_MESSAGE = ("Your bank account change request has been approved by HR. "
                    "Your bank details have been updated successfully.")
APPROVED_SUBJECT = "Your Bank Account Change Request Has Been Approved"
REJECTED_TITLE = "Bank Change Request Rejected"
REJECTED_SUBJECT = "Your Bank Account Change Request Has Been Rejected"

EMPLOYEE_LINK = "/portal/bank-change-requests"


def link_hr(r: BankChangeRequest) -> str:
    return f"/app/bank-change/request/{r.id}"


def _address(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value if "@" in value else None


def personal_email(employee: Optional[Employee]) -> Optional[str]:
    if employee is None:
        return None
    return _address(employee.personal_email) or _address(employee.work_email)


def _display_name(employee: Employee) -> str:
    return employee_full_name(employee) or employee.employee_code


def _queue_employee_email(db: Session, r: BankChangeRequest, kind: str, subject: str, paragraphs: list[str]) -> None:
    employee = r.employee
    address = personal_email(employee)
    if not address:
        logger.warning("Bank change %s: no email address on file for employee %s; email not queued",
                       r.request_no, r.employee_id)
        return
    settings = email_settings(db)
    if not can_send(settings) or not settings.notify_request_decided:
        logger.info("Bank change %s: email is switched off in Settings > Email; %s email not queued",
                    r.request_no, kind)
        return
    html, text = template.render(db, subject, paragraphs, link=EMPLOYEE_LINK, link_label="Open Employee Portal")
    message = queue(db, address, subject, html, text, category=kind, related_type=EMAIL_RELATED_TYPE,
                    related_id=r.id, employee_id=r.employee_id)
    logger.info("Bank change %s: %s email queued for employee %s (outbox status %s)", r.request_no, kind,
                r.employee_id, message.status)


def submitted(db: Session, r: BankChangeRequest, actor: AdminUser) -> None:
    """Tell HR a request is waiting (in-app only)."""
    with guarded(db, T_SUBMITTED):
        employee = r.employee
        person = f"{_display_name(employee)} ({employee.employee_code})"
        notify_users(
            db, hr_user_ids(db), T_SUBMITTED, f"Bank change request from {person}",
            f"{person} submitted bank change request {r.request_no}. It awaits HR approval.",
            link_hr(r), exclude=[actor.id],
        )
    with guarded(db, f"{T_SUBMITTED} alert"):
        _queue_security_alert(db, r)


SUBMITTED_SUBJECT = "A request to change your salary bank account was made"


def _queue_security_alert(db: Session, r: BankChangeRequest) -> None:
    """A stolen portal login could redirect the salary, so the employee hears of every request at once,
    on every address on file. Sent whenever email is set up; the notification toggles do not apply."""
    employee = r.employee
    addresses = list(dict.fromkeys(a for a in (_address(employee.personal_email), _address(employee.work_email)) if a))
    settings = email_settings(db)
    if not addresses or not can_send(settings):
        return
    html, text = template.render(db, SUBMITTED_SUBJECT, [
        f"Hi {_display_name(employee)},",
        f"A request ({r.request_no}) to pay your salary into a new bank account was submitted from your "
        "Employee Portal login.",
        f"New account: {r.new_bank_name}, {mask_account(r.new_account_number)}",
        "If you made this request, no action is needed; HR will review it.",
        "If you did not, contact HR immediately and change your portal password.",
        "Regards,",
        "HR Team",
    ], link=EMPLOYEE_LINK, link_label="Open Employee Portal")
    for address in addresses:
        queue(db, address, SUBMITTED_SUBJECT, html, text, category=T_SUBMITTED, related_type=EMAIL_RELATED_TYPE,
              related_id=r.id, employee_id=r.employee_id)


def approved(db: Session, r: BankChangeRequest) -> None:
    with guarded(db, T_APPROVED):
        notify_users(db, [user_id_for_employee(db, r.employee_id)], T_APPROVED, APPROVED_TITLE, APPROVED_MESSAGE,
                     EMPLOYEE_LINK)
    with guarded(db, f"{T_APPROVED} email"):
        _queue_employee_email(db, r, T_APPROVED, APPROVED_SUBJECT, [
            f"Hi {_display_name(r.employee)},",
            "Your bank account change request has been approved by the HR team.",
            "Your updated bank details have been successfully saved in the HRMS system.",
            "Request Status: Approved",
            f"Bank Name: {r.new_bank_name}",
            f"Account Number: {mask_account(r.new_account_number)}",
            "You can log in to the Employee Portal to view your updated bank details.",
            "Regards,",
            "HR Team",
        ])


def rejected(db: Session, r: BankChangeRequest) -> None:
    reason = r.hr_remarks or ""
    with guarded(db, T_REJECTED):
        notify_users(
            db, [user_id_for_employee(db, r.employee_id)], T_REJECTED, REJECTED_TITLE,
            f"Your bank account change request has been rejected by HR. Reason: {reason} "
            "Your existing bank details are unchanged.",
            EMPLOYEE_LINK,
        )
    with guarded(db, f"{T_REJECTED} email"):
        _queue_employee_email(db, r, T_REJECTED, REJECTED_SUBJECT, [
            f"Hi {_display_name(r.employee)},",
            f"Your bank account change request {r.request_no} has been rejected by the HR team.",
            f"Reason: {reason}",
            "Your existing bank details have not been changed.",
            "If you need clarification, please contact HR.",
            "Regards,",
            "HR Team",
        ])
