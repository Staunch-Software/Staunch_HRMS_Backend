"""The resignation workflow: submit, reporting manager decision, HR decision,
exit checklist and notice details, completion. Strictly sequential: HR can
decide only after the manager approved (or when the manager step does not
apply). Functions flush but never commit; the API commits, or rolls back on
a ResignationError.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import tenancy
from app.models.employee import Employee
from app.models.final_settlement import FS_APPROVED, FS_OPEN_STATUSES, FS_PAID, FinalSettlement
from app.models.resignation import (
    CAT_ACCESS,
    CAT_ASSET,
    CAT_HANDOVER,
    CAT_WORK,
    DOC_TYPES,
    DS_PUBLISHED,
    DS_SUPERSEDED,
    EXIT_CATEGORIES,
    ITEM_COMPLETED,
    ITEM_DONE,
    ITEM_PENDING,
    ITEM_STATUSES,
    RS_EXIT_COMPLETED,
    RS_HR_APPROVED,
    RS_OPEN,
    RS_PENDING_HR,
    RS_PENDING_MANAGER,
    RS_REJECTED_BY_HR,
    RS_REJECTED_BY_MANAGER,
    RS_WITHDRAWN,
    STEP_APPROVED,
    STEP_PENDING,
    STEP_REJECTED,
    STEP_SKIPPED,
    ResignationEvent,
    ResignationExitItem,
    ResignationRequest,
)
from app.models.user import AdminUser
from app.services import audit
from app.services.final_settlement import calculate as settlement_calc
from app.services.reporting import employee_full_name
from app.services.resignation import notify

# Standard exit checklist created when HR approves a resignation; HR can add,
# waive or remove items on the request.
DEFAULT_EXIT_ITEMS = (
    (CAT_HANDOVER, "Hand over ongoing work and responsibilities"),
    (CAT_HANDOVER, "Knowledge transfer to the team or successor"),
    (CAT_WORK, "Document pending tasks, deliverables and open items"),
    (CAT_ASSET, "Return laptop and accessories"),
    (CAT_ASSET, "Return ID / access card and other company assets"),
    (CAT_ACCESS, "Remove email, system and application access"),
)


class ResignationError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def actor_name(user: Optional[AdminUser]) -> Optional[str]:
    if user is None:
        return None
    if user.employee is not None:
        return employee_full_name(user.employee) or user.employee.employee_code
    return user.username


def actor_name_for_employee(employee: Optional[Employee]) -> Optional[str]:
    if employee is None:
        return None
    return employee_full_name(employee) or employee.employee_code


def _clean(text: Optional[str]) -> Optional[str]:
    text = (text or "").strip()
    return text or None


def _need_remarks(remarks: Optional[str], what: str) -> str:
    remarks = _clean(remarks)
    if remarks is None:
        raise ResignationError(f"Remarks are required to {what}.", 422)
    return remarks


def _label(r: ResignationRequest) -> str:
    e = r.employee
    return f"resignation {r.request_no} of {e.employee_code if e else r.employee_id}"


def record_event(db: Session, r: ResignationRequest, event: str, actor: Optional[AdminUser], *,
                 from_status: Optional[str] = None, to_status: Optional[str] = None,
                 remarks: Optional[str] = None, summary: Optional[str] = None) -> None:
    """The workflow history row plus the HRMS activity-log entry."""
    db.add(ResignationEvent(resignation=r, event=event, from_status=from_status, to_status=to_status,
                            actor_user_id=getattr(actor, "id", None), actor_name=actor_name(actor), remarks=remarks))
    audit.record(db, actor, f"resignation.{event.lower()}", entity_type="resignation", entity_id=r.id,
                 employee_id=r.employee_id, summary=summary or f"{event.replace('_', ' ').capitalize()}: {_label(r)}",
                 details={"from": from_status, "to": to_status, **({"remarks": remarks} if remarks else {})})


def _not_self(user: AdminUser, r: ResignationRequest, action: str) -> None:
    if user.employee_id is not None and user.employee_id == r.employee_id:
        raise ResignationError(f"You cannot {action} your own resignation.", 403)


def settlement_required() -> bool:
    """Final Settlement is part of Payroll; without Payroll the exit does not wait for one."""
    return tenancy.module_enabled("payroll")


# --- lookups --------------------------------------------------------------------

def open_resignation(db: Session, employee_id: int) -> Optional[ResignationRequest]:
    return (db.query(ResignationRequest)
            .filter(ResignationRequest.employee_id == employee_id, ResignationRequest.status.in_(RS_OPEN))
            .order_by(ResignationRequest.id.desc()).first())


def eligible_manager(db: Session, employee: Employee) -> Optional[Employee]:
    """The reporting manager, when they can act: active, not the employee
    themselves and with an active login. Otherwise the manager step is
    skipped and the request goes straight to HR."""
    from app.services.leave.workflow import has_active_login

    manager = db.get(Employee, employee.reporting_manager_id) if employee.reporting_manager_id else None
    if (manager is None or manager.id == employee.id or (manager.status or "").strip().lower() != "active"
            or not has_active_login(db, manager.id)):
        return None
    return manager


def is_reporting_manager(user: AdminUser, r: ResignationRequest) -> bool:
    employee = r.employee
    return bool(user.employee_id is not None and employee is not None
                and employee.reporting_manager_id == user.employee_id and employee.id != user.employee_id)


def latest_settlement(db: Session, employee_id: int) -> Optional[FinalSettlement]:
    return (db.query(FinalSettlement)
            .filter(FinalSettlement.employee_id == employee_id, FinalSettlement.status.in_(FS_OPEN_STATUSES))
            .order_by(FinalSettlement.id.desc()).first())


def default_notice_days(db: Session) -> int:
    return int(settlement_calc.get_settings(db).default_notice_days or 0)


# --- submit / withdraw ----------------------------------------------------------

def submit(db: Session, employee: Employee, user: AdminUser, proposed_last_working_day: date, reason: str,
           comments: Optional[str]) -> ResignationRequest:
    today = date.today()
    if (employee.status or "").strip().lower() != "active":
        raise ResignationError("Only an active employee can submit a resignation.", 409)
    reason = _clean(reason)
    if reason is None:
        raise ResignationError("The reason for resignation is required.", 422)
    if proposed_last_working_day < today:
        raise ResignationError("The proposed last working day cannot be in the past.", 422)
    existing = open_resignation(db, employee.id)
    if existing is not None:
        raise ResignationError(f"You already have an open resignation ({existing.request_no}).", 409)

    manager = eligible_manager(db, employee)
    r = ResignationRequest(
        request_no=f"TMP-{employee.id}-{_now().timestamp()}", employee_id=employee.id,
        status=RS_PENDING_MANAGER if manager else RS_PENDING_HR,
        resignation_date=today, proposed_last_working_day=proposed_last_working_day,
        reason=reason, comments=_clean(comments),
        manager_id=manager.id if manager else None,
        manager_status=STEP_PENDING if manager else STEP_SKIPPED, hr_status=STEP_PENDING,
    )
    r.employee = employee
    db.add(r)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ResignationError("You already have an open resignation.", 409) from None
    r.request_no = f"RES-{today.year}-{r.id:05d}"
    record_event(db, r, "SUBMITTED", user, to_status=r.status, remarks=r.comments,
                 summary=f"Submitted {_label(r)} (proposed last working day {proposed_last_working_day:%d %b %Y})")
    db.flush()
    notify.submitted(db, r, user)
    return r


def withdraw(db: Session, r: ResignationRequest, user: AdminUser, remarks: Optional[str]) -> ResignationRequest:
    if r.employee_id != user.employee_id:
        raise ResignationError("Resignation not found.", 404)
    if r.status not in (RS_PENDING_MANAGER, RS_PENDING_HR):
        raise ResignationError("Only a resignation that is still pending approval can be withdrawn.", 409)
    previous = r.status
    r.status = RS_WITHDRAWN
    r.withdrawn_at = _now()
    r.withdrawn_reason = _clean(remarks)
    record_event(db, r, "WITHDRAWN", user, from_status=previous, to_status=r.status, remarks=r.withdrawn_reason)
    db.flush()
    notify.withdrawn(db, r, user)
    return r


# --- manager step ---------------------------------------------------------------

def manager_decide(db: Session, r: ResignationRequest, user: AdminUser, approve: bool,
                   remarks: Optional[str]) -> ResignationRequest:
    if not is_reporting_manager(user, r):
        raise ResignationError("Resignation not found.", 404)
    if r.status != RS_PENDING_MANAGER:
        raise ResignationError(f"This resignation is not awaiting manager approval (status {r.status}).", 409)
    remarks = _clean(remarks) if approve else _need_remarks(remarks, "reject a resignation")
    previous = r.status
    r.manager_id = user.employee_id
    r.manager_action_by = user.id
    r.manager_action_at = _now()
    r.manager_remarks = remarks
    r.manager_status = STEP_APPROVED if approve else STEP_REJECTED
    r.status = RS_PENDING_HR if approve else RS_REJECTED_BY_MANAGER
    record_event(db, r, "MANAGER_APPROVED" if approve else "MANAGER_REJECTED", user, from_status=previous,
                 to_status=r.status, remarks=remarks)
    db.flush()
    notify.manager_decided(db, r, user, approve)
    return r


# --- HR step --------------------------------------------------------------------

def _require_hr_step(r: ResignationRequest, action: str) -> None:
    if r.status == RS_PENDING_MANAGER:
        raise ResignationError(f"This resignation is waiting for the reporting manager's approval. HR can {action} "
                               "it after the manager approves.", 409)
    if r.status != RS_PENDING_HR:
        raise ResignationError(f"Only a resignation pending with HR can be {action}d (status {r.status}).", 409)


def notice_end(start: date, days: int) -> date:
    return start + timedelta(days=max(days, 1) - 1)


def _validated_dates(r: ResignationRequest, lwd: date, start: date, days: int) -> None:
    if lwd < r.resignation_date:
        raise ResignationError("The last working day cannot be before the resignation date.", 422)
    if start > lwd:
        raise ResignationError("The notice period cannot start after the last working day.", 422)
    if days < 0:
        raise ResignationError("The notice period cannot be negative.", 422)


def _sync_employee_notice(db: Session, r: ResignationRequest, user: AdminUser) -> None:
    """The leave, attendance and settlement logic read Employee.notice_start_date."""
    employee = r.employee
    if employee.notice_start_date != r.notice_start_date:
        diff = audit.changes({"notice_start_date": employee.notice_start_date},
                             {"notice_start_date": r.notice_start_date})
        employee.notice_start_date = r.notice_start_date
        audit.record(db, user, "employee.notice_start", entity_type="employee", entity_id=employee.id,
                     employee_id=employee.id, details=diff,
                     summary=f"Notice period start set to {r.notice_start_date:%d %b %Y} from {_label(r)}")


def hr_approve(db: Session, r: ResignationRequest, user: AdminUser, remarks: Optional[str],
               confirmed_last_working_day: Optional[date], notice_period_days: Optional[int],
               notice_start_date: Optional[date]) -> ResignationRequest:
    _not_self(user, r, "approve")
    _require_hr_step(r, "approve")
    lwd = confirmed_last_working_day or r.proposed_last_working_day
    start = notice_start_date or r.resignation_date
    days = notice_period_days if notice_period_days is not None else default_notice_days(db)
    _validated_dates(r, lwd, start, days)
    previous = r.status
    r.confirmed_last_working_day, r.notice_start_date, r.notice_period_days = lwd, start, days
    r.notice_end_date = notice_end(start, days)
    r.hr_action_by, r.hr_action_at, r.hr_remarks = user.id, _now(), _clean(remarks)
    r.hr_status = STEP_APPROVED
    r.status = RS_HR_APPROVED
    _sync_employee_notice(db, r, user)
    for order, (category, title) in enumerate(DEFAULT_EXIT_ITEMS, start=1):
        db.add(ResignationExitItem(resignation=r, category=category, title=title, status=ITEM_PENDING,
                                   sort_order=order))
    record_event(db, r, "HR_APPROVED", user, from_status=previous, to_status=r.status, remarks=r.hr_remarks,
                 summary=f"HR approved {_label(r)}; last working day {lwd:%d %b %Y}")
    db.flush()
    notify.hr_decided(db, r, user, True)
    return r


def hr_reject(db: Session, r: ResignationRequest, user: AdminUser, remarks: Optional[str]) -> ResignationRequest:
    _not_self(user, r, "reject")
    _require_hr_step(r, "reject")
    remarks = _need_remarks(remarks, "reject a resignation")
    previous = r.status
    r.hr_action_by, r.hr_action_at, r.hr_remarks = user.id, _now(), remarks
    r.hr_status = STEP_REJECTED
    r.status = RS_REJECTED_BY_HR
    record_event(db, r, "HR_REJECTED", user, from_status=previous, to_status=r.status, remarks=remarks)
    db.flush()
    notify.hr_decided(db, r, user, False)
    return r


# --- exit management ------------------------------------------------------------

def _require_exit_in_progress(r: ResignationRequest) -> None:
    if r.status != RS_HR_APPROVED:
        raise ResignationError("The exit process is open only for a resignation approved by HR and not yet completed.",
                               409)


def update_exit_details(db: Session, r: ResignationRequest, user: AdminUser, remarks: Optional[str],
                        confirmed_last_working_day: Optional[date], notice_period_days: Optional[int],
                        notice_start_date: Optional[date]) -> ResignationRequest:
    _not_self(user, r, "change the exit details of")
    _require_exit_in_progress(r)
    lwd = confirmed_last_working_day or r.confirmed_last_working_day
    start = notice_start_date or r.notice_start_date
    days = notice_period_days if notice_period_days is not None else r.notice_period_days or 0
    _validated_dates(r, lwd, start, days)
    before = {"confirmed_last_working_day": r.confirmed_last_working_day, "notice_period_days": r.notice_period_days,
              "notice_start_date": r.notice_start_date}
    r.confirmed_last_working_day, r.notice_start_date, r.notice_period_days = lwd, start, days
    r.notice_end_date = notice_end(start, days)
    diff = audit.changes(before, {"confirmed_last_working_day": lwd, "notice_period_days": days,
                                  "notice_start_date": start})
    if not diff:
        return r
    _sync_employee_notice(db, r, user)
    record_event(db, r, "EXIT_DETAILS_UPDATED", user, from_status=r.status, to_status=r.status,
                 remarks=_clean(remarks), summary=f"Updated notice / last working day of {_label(r)} "
                                                  f"({', '.join(diff)})")
    db.flush()
    return r


def _item(r: ResignationRequest, item_id: int) -> ResignationExitItem:
    item = next((i for i in r.exit_items if i.id == item_id), None)
    if item is None:
        raise ResignationError("Exit checklist item not found.", 404)
    return item


def _check_responsible(db: Session, employee_id: Optional[int]) -> None:
    if employee_id is not None and db.get(Employee, employee_id) is None:
        raise ResignationError("The responsible employee was not found.", 404)


def add_exit_item(db: Session, r: ResignationRequest, user: AdminUser, category: str, title: str,
                  description: Optional[str], responsible_employee_id: Optional[int],
                  responsible_name: Optional[str]) -> ResignationExitItem:
    _not_self(user, r, "change the exit checklist of")
    _require_exit_in_progress(r)
    if category not in EXIT_CATEGORIES:
        raise ResignationError(f"category must be one of {', '.join(EXIT_CATEGORIES)}.", 422)
    _check_responsible(db, responsible_employee_id)
    item = ResignationExitItem(resignation=r, category=category, title=title.strip(),
                               description=_clean(description), responsible_employee_id=responsible_employee_id,
                               responsible_name=_clean(responsible_name), status=ITEM_PENDING,
                               sort_order=len(r.exit_items) + 1)
    db.add(item)
    record_event(db, r, "EXIT_ITEM_ADDED", user, from_status=r.status, to_status=r.status, remarks=item.title)
    db.flush()
    return item


def update_exit_item(db: Session, r: ResignationRequest, user: AdminUser, item_id: int, values: dict) -> ResignationExitItem:
    _not_self(user, r, "change the exit checklist of")
    _require_exit_in_progress(r)
    item = _item(r, item_id)
    if "responsible_employee_id" in values:
        _check_responsible(db, values["responsible_employee_id"])
    status = values.get("status")
    if status is not None and status not in ITEM_STATUSES:
        raise ResignationError(f"status must be one of {', '.join(ITEM_STATUSES)}.", 422)
    for field in ("title", "description", "responsible_employee_id", "responsible_name", "remarks"):
        if field in values:
            value = values[field]
            setattr(item, field, _clean(value) if isinstance(value, str) else value)
    if status is not None and status != item.status:
        item.status = status
        item.completed_by = user.id if status in ITEM_DONE else None
        item.completed_at = _now() if status in ITEM_DONE else None
        record_event(db, r, f"EXIT_ITEM_{status}", user, from_status=r.status, to_status=r.status,
                     remarks=_clean(f"{item.title}" + (f": {item.remarks}" if item.remarks else "")))
    db.flush()
    return item


def delete_exit_item(db: Session, r: ResignationRequest, user: AdminUser, item_id: int) -> None:
    _not_self(user, r, "change the exit checklist of")
    _require_exit_in_progress(r)
    item = _item(r, item_id)
    record_event(db, r, "EXIT_ITEM_REMOVED", user, from_status=r.status, to_status=r.status, remarks=item.title)
    r.exit_items.remove(item)
    db.flush()


def pending_exit_items(r: ResignationRequest) -> list[ResignationExitItem]:
    return [i for i in r.exit_items if i.status not in ITEM_DONE]


def active_documents(r: ResignationRequest) -> dict:
    """{doc_type: its newest version that is not superseded}."""
    current: dict = {}
    for doc in r.documents:
        if doc.status != DS_SUPERSEDED and (doc.doc_type not in current or doc.version > current[doc.doc_type].version):
            current[doc.doc_type] = doc
    return current


def documents_published(r: ResignationRequest) -> bool:
    docs = active_documents(r)
    return all(t in docs and docs[t].status == DS_PUBLISHED for t in DOC_TYPES)


def exit_blockers(db: Session, r: ResignationRequest) -> list[str]:
    """Why the exit cannot be completed yet (empty: it can)."""
    blockers = []
    pending = pending_exit_items(r)
    if pending:
        blockers.append(f"{len(pending)} exit checklist item(s) are still pending.")
    if not documents_published(r):
        blockers.append("The relieving and experience letters are not both published.")
    if not settlement_required():
        return blockers
    settlement = latest_settlement(db, r.employee_id)
    if settlement is None:
        blockers.append("The final settlement has not been created.")
    elif settlement.status not in (FS_APPROVED, FS_PAID):
        blockers.append("The final settlement is not approved yet.")
    return blockers


def complete_exit(db: Session, r: ResignationRequest, user: AdminUser, remarks: Optional[str]) -> ResignationRequest:
    _not_self(user, r, "complete the exit of")
    _require_exit_in_progress(r)
    blockers = exit_blockers(db, r)
    if blockers:
        raise ResignationError("The exit cannot be completed: " + " ".join(blockers), 409)
    previous = r.status
    r.status = RS_EXIT_COMPLETED
    r.exit_completed_by, r.exit_completed_at, r.exit_remarks = user.id, _now(), _clean(remarks)
    record_event(db, r, "EXIT_COMPLETED", user, from_status=previous, to_status=r.status, remarks=r.exit_remarks)
    db.flush()
    notify.exit_completed(db, r, user)
    return r


def exit_pending_for_settlement(db: Session, employee_id: int) -> Optional[ResignationRequest]:
    """An approved resignation whose letters are not published yet. Approving
    the final settlement deactivates the employee's login, which would lock
    them out of downloading their letters."""
    r = (db.query(ResignationRequest)
         .filter(ResignationRequest.employee_id == employee_id, ResignationRequest.status == RS_HR_APPROVED)
         .order_by(ResignationRequest.id.desc()).first())
    if r is not None and not documents_published(r):
        return r
    return None
