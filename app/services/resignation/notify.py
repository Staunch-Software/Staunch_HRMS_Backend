"""In-app notifications and queued emails of the resignation workflow, on
the existing notification and email services. Every hook is guarded: a
failure is logged and never undoes the workflow step. The email is guarded
on its own, so a failed email never drops the in-app notification.

Duplicates (same login, type, link and message) are skipped.
"""
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.notification import Notification
from app.models.resignation import DOC_LABELS, STEP_SKIPPED, ResignationDocument, ResignationRequest
from app.models.user import AdminUser
from app.services.email import template
from app.services.email.outbox import queue, queue_for_users
from app.services.email.settings import can_send, email_settings, employee_email
from app.services.notifications import guarded, hr_user_ids, notify_users, user_id_for_employee
from app.services.reporting import employee_full_name

EMAIL_SUBMITTED = "notify_request_submitted"
EMAIL_DECIDED = "notify_request_decided"

T_SUBMITTED = "RESIGNATION_SUBMITTED"
T_WITHDRAWN = "RESIGNATION_WITHDRAWN"
T_MANAGER_APPROVED = "RESIGNATION_MANAGER_APPROVED"
T_MANAGER_REJECTED = "RESIGNATION_MANAGER_REJECTED"
T_HR_APPROVED = "RESIGNATION_HR_APPROVED"
T_HR_REJECTED = "RESIGNATION_HR_REJECTED"
T_DOCS_SENT = "RESIGNATION_DOCS_SENT"
T_DOC_DECISION = "RESIGNATION_DOC_DECISION"
T_DOCS_PUBLISHED = "RESIGNATION_DOCS_PUBLISHED"
T_EXIT_COMPLETED = "RESIGNATION_EXIT_COMPLETED"


def link_employee(r: ResignationRequest) -> str:
    return f"/portal/resignation/{r.id}"


def link_manager(r: ResignationRequest) -> str:
    return f"/portal/team-resignations/{r.id}"


def link_hr(r: ResignationRequest) -> str:
    return f"/app/resignation/request/{r.id}"


def who(employee: Optional[Employee]) -> str:
    if employee is None:
        return "An employee"
    name = employee_full_name(employee) or employee.employee_code
    return f"{name} ({employee.employee_code})" if name != employee.employee_code else name


def _day(value) -> str:
    return value.strftime("%d %b %Y") if value else "-"


def employee_user(db: Session, r: ResignationRequest) -> Optional[int]:
    return user_id_for_employee(db, r.employee_id)


def manager_user(db: Session, r: ResignationRequest) -> Optional[int]:
    """The reporting manager's login; none when the manager step was skipped."""
    if r.manager_status == STEP_SKIPPED:
        return None
    employee = r.employee
    manager_id = employee.reporting_manager_id if employee is not None else None
    return user_id_for_employee(db, manager_id or r.manager_id)


def _fresh(db: Session, user_ids: Iterable[Optional[int]], type: str, link: str, message: str) -> list[int]:
    ids = sorted({uid for uid in user_ids if uid is not None})
    if not ids:
        return []
    seen = {
        row[0] for row in db.query(Notification.user_id).filter(
            Notification.user_id.in_(ids), Notification.type == type, Notification.link == link,
            Notification.message == message,
        )
    }
    return [uid for uid in ids if uid not in seen]


def _send(db: Session, user_ids: Iterable[Optional[int]], type: str, title: str, message: str, link: str,
          email: str, actor: Optional[AdminUser] = None) -> None:
    ids = _fresh(db, user_ids, type, link, message)
    if actor is not None:
        ids = [uid for uid in ids if uid != actor.id]
    if not ids:
        return
    notify_users(db, ids, type, title, message, link)
    with guarded(db, f"{type} email"):
        queue_for_users(db, ids, email, title, title, [message], link, category=type,
                        related=("resignation", link.rsplit("/", 1)[-1]))


def _with_remarks(text: str, remarks: Optional[str]) -> str:
    return f"{text} Remarks: {remarks}" if remarks else text


def submitted(db: Session, r: ResignationRequest, actor: AdminUser) -> None:
    with guarded(db, T_SUBMITTED):
        person = who(r.employee)
        title = f"Resignation submitted by {person}"
        text = (f"{person} submitted resignation {r.request_no} with a proposed last working day of "
                f"{_day(r.proposed_last_working_day)}.")
        manager = manager_user(db, r)
        _send(db, [manager], T_SUBMITTED, title, text + " Awaiting your approval.", link_manager(r),
              EMAIL_SUBMITTED, actor)
        hr_text = text + (" Awaiting the reporting manager's approval." if manager else " It awaits HR approval.")
        _send(db, hr_user_ids(db), T_SUBMITTED, title, hr_text, link_hr(r), EMAIL_SUBMITTED, actor)


def withdrawn(db: Session, r: ResignationRequest, actor: AdminUser) -> None:
    with guarded(db, T_WITHDRAWN):
        person = who(r.employee)
        title = f"Resignation withdrawn by {person}"
        text = f"{person} withdrew resignation {r.request_no}. No action is needed."
        _send(db, [manager_user(db, r)], T_WITHDRAWN, title, text, link_manager(r), EMAIL_DECIDED, actor)
        _send(db, hr_user_ids(db), T_WITHDRAWN, title, text, link_hr(r), EMAIL_DECIDED, actor)


def manager_decided(db: Session, r: ResignationRequest, actor: AdminUser, approve: bool) -> None:
    kind = T_MANAGER_APPROVED if approve else T_MANAGER_REJECTED
    with guarded(db, kind):
        person = who(r.employee)
        manager = who(actor.employee) if actor.employee else actor.username
        if approve:
            _send(db, [employee_user(db, r)], kind, "Your resignation was approved by your manager",
                  _with_remarks(f"{r.request_no}: approved by {manager}. It now awaits HR approval.", r.manager_remarks),
                  link_employee(r), EMAIL_DECIDED, actor)
            _send(db, hr_user_ids(db), kind, f"Resignation of {person} awaits HR approval",
                  _with_remarks(f"{r.request_no}: approved by manager {manager}.", r.manager_remarks),
                  link_hr(r), EMAIL_DECIDED, actor)
        else:
            _send(db, [employee_user(db, r)], kind, "Your resignation was rejected by your manager",
                  _with_remarks(f"{r.request_no}: rejected by {manager}.", r.manager_remarks),
                  link_employee(r), EMAIL_DECIDED, actor)
            _send(db, hr_user_ids(db), kind, f"Resignation of {person} rejected by manager",
                  _with_remarks(f"{r.request_no}: rejected by manager {manager}.", r.manager_remarks),
                  link_hr(r), EMAIL_DECIDED, actor)


def hr_decided(db: Session, r: ResignationRequest, actor: AdminUser, approve: bool) -> None:
    kind = T_HR_APPROVED if approve else T_HR_REJECTED
    with guarded(db, kind):
        person = who(r.employee)
        if approve:
            text = (f"{r.request_no}: approved by HR. Last working day: {_day(r.confirmed_last_working_day)}. "
                    "The exit process has started.")
            _send(db, [employee_user(db, r)], kind, "Your resignation was approved by HR",
                  _with_remarks(text, r.hr_remarks), link_employee(r), EMAIL_DECIDED, actor)
            _send(db, [manager_user(db, r)], kind, f"Resignation of {person} approved by HR",
                  _with_remarks(text, r.hr_remarks), link_manager(r), EMAIL_DECIDED, actor)
        else:
            text = f"{r.request_no}: rejected by HR."
            _send(db, [employee_user(db, r)], kind, "Your resignation was rejected by HR",
                  _with_remarks(text, r.hr_remarks), link_employee(r), EMAIL_DECIDED, actor)
            _send(db, [manager_user(db, r)], kind, f"Resignation of {person} rejected by HR",
                  _with_remarks(text, r.hr_remarks), link_manager(r), EMAIL_DECIDED, actor)


def documents_sent(db: Session, r: ResignationRequest, actor: AdminUser, docs: list[ResignationDocument]) -> None:
    with guarded(db, T_DOCS_SENT):
        names = " and ".join(DOC_LABELS[d.doc_type] for d in docs)
        refs = ", ".join(f"{d.reference_no} v{d.version}" for d in docs)
        _send(db, [manager_user(db, r)], T_DOCS_SENT, f"Exit documents of {who(r.employee)} await your approval",
              f"HR sent the {names} ({refs}) for your review.", link_manager(r), EMAIL_DECIDED, actor)


def document_manager_decided(db: Session, r: ResignationRequest, doc: ResignationDocument, actor: AdminUser,
                             approve: bool) -> None:
    with guarded(db, T_DOC_DECISION):
        label = DOC_LABELS[doc.doc_type]
        manager = who(actor.employee) if actor.employee else actor.username
        verb = "approved" if approve else "rejected"
        base = f"The {label} ({doc.reference_no} v{doc.version}) was {verb} by manager {manager}."
        if approve:
            base += " It awaits HR final approval."
        message = _with_remarks(base, doc.manager_remarks)
        _send(db, [employee_user(db, r)], T_DOC_DECISION, f"Your {label} was {verb} by your manager", message,
              link_employee(r), EMAIL_DECIDED, actor)
        _send(db, hr_user_ids(db), T_DOC_DECISION, f"{label} of {who(r.employee)} {verb} by manager", message,
              link_hr(r), EMAIL_DECIDED, actor)


def documents_published(db: Session, r: ResignationRequest, actor: AdminUser) -> None:
    with guarded(db, T_DOCS_PUBLISHED):
        text = f"The Relieving Letter and Experience Letter for {r.request_no} are published."
        _send(db, [employee_user(db, r)], T_DOCS_PUBLISHED, "Your exit documents are ready",
              text + " You can download them from Resignation > My Documents.", link_employee(r), EMAIL_DECIDED,
              actor)
        _send(db, [manager_user(db, r)], T_DOCS_PUBLISHED, f"Exit documents of {who(r.employee)} published", text,
              link_manager(r), EMAIL_DECIDED, actor)


def exit_completed(db: Session, r: ResignationRequest, actor: AdminUser) -> None:
    with guarded(db, T_EXIT_COMPLETED):
        text = f"The exit process for {r.request_no} is complete."
        title, message = "Your exit is complete", _with_remarks(text, r.exit_remarks)
        # The final settlement has usually deactivated the employee's login by now, so this one goes to
        # the employee's own login and address directly instead of the active-login lookup.
        login = db.query(AdminUser.id).filter(AdminUser.employee_id == r.employee_id).first()
        ids = _fresh(db, [login[0] if login else None], T_EXIT_COMPLETED, link_employee(r), message)
        notify_users(db, ids, T_EXIT_COMPLETED, title, message, link_employee(r))
        with guarded(db, f"{T_EXIT_COMPLETED} email"):
            address = employee_email(r.employee)
            settings = email_settings(db)
            if ids and address and can_send(settings) and settings.notify_request_decided:
                html, plain = template.render(db, title, [message], link=link_employee(r))
                queue(db, address, title, html, plain, category=T_EXIT_COMPLETED, related_type="resignation",
                      related_id=r.id, employee_id=r.employee_id)
        _send(db, [manager_user(db, r)], T_EXIT_COMPLETED, f"Exit of {who(r.employee)} is complete", text,
              link_manager(r), EMAIL_DECIDED, actor)
