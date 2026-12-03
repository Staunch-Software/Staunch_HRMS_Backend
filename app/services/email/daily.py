"""Daily emails at Settings > Email > reminder time (server local time):
each manager's pending approvals, and HR's pending summary. Each runs at
most once a day, within GRACE of the set time, and is skipped when there is
nothing pending."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.email import EmailSettings
from app.models.employee import Employee
from app.models.leave import STATUS_PENDING_HR, STATUS_PENDING_MANAGER, LeaveApplication, PermissionRequest
from app.models.mobile_attendance import MobilePunch
from app.models.regularization import AttendanceRegularization
from app.models.wfh import WfhRequest
from app.services.email import template
from app.services.email.outbox import queue
from app.services.email.settings import can_send, email_settings, employee_email, user_email
from app.services.notifications import hr_user_ids

GRACE = timedelta(hours=3)
REQUEST_MODELS = (
    (LeaveApplication, "leave request", LeaveApplication.from_date),
    (PermissionRequest, "permission request", PermissionRequest.date),
    (WfhRequest, "work from home request", WfhRequest.from_date),
    (AttendanceRegularization, "missed punch request", AttendanceRegularization.date),
)


def parse_time(value: Optional[str]) -> tuple[int, int]:
    try:
        hour, minute = (int(part) for part in (value or "").strip().split(":"))
    except ValueError as exc:
        raise ValueError(f"Time must be HH:MM, got {value!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Time out of range: {value!r}")
    return hour, minute


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _approver_id(db: Session, request) -> Optional[int]:
    from app.services.leave import workflow

    manager = workflow.approving_manager(db, request.employee, workflow.request_type_of(request))
    return manager.id if manager is not None else request.manager_id


def pending_by_manager(db: Session) -> dict[int, list]:
    result: dict[int, list] = defaultdict(list)
    for model, _, order in REQUEST_MODELS:
        for request in db.query(model).filter(model.status == STATUS_PENDING_MANAGER).order_by(order, model.id):
            manager_id = _approver_id(db, request)
            if manager_id is not None:
                result[manager_id].append(request)
    return result


def manager_reminders(db: Session) -> int:
    """Queues one reminder per manager with pending requests. No commit."""
    from app.services.leave.notify import describe, who

    count = 0
    for manager_id, requests in sorted(pending_by_manager(db).items()):
        address = employee_email(db.get(Employee, manager_id))
        if not address:
            continue
        noun = _plural(len(requests), "request")
        html, text = template.render(
            db, f"{noun} waiting for your approval",
            ["Good morning. These requests from your team are waiting for you:"],
            items=[f"{who(r.employee)}: {describe(r)}" for r in requests],
            link="/portal/team-approvals", link_label="Open Team Approvals",
        )
        queue(db, address, f"Reminder: {noun} waiting for your approval", html, text,
              category="MANAGER_REMINDER", employee_id=manager_id)
        count += 1
    return count


def hr_pending_counts(db: Session) -> list[tuple[str, int]]:
    from app.models.mobile_attendance import PUNCH_FLAGGED

    counts = []
    for model, noun, _ in REQUEST_MODELS:
        counts.append((noun, db.query(func.count(model.id)).filter(model.status == STATUS_PENDING_HR).scalar() or 0))
    flagged = db.query(func.count(MobilePunch.id)).filter(MobilePunch.status == PUNCH_FLAGGED).scalar() or 0
    counts.append(("flagged mobile punch", flagged))
    return [(noun, n) for noun, n in counts if n]


def hr_summary(db: Session) -> int:
    counts = hr_pending_counts(db)
    if not counts:
        return 0
    total = sum(n for _, n in counts)
    html, text = template.render(
        db, f"{_plural(total, 'item')} waiting for HR",
        ["Here is what is waiting for HR approval today:"],
        items=[_plural(n, noun) for noun, n in counts],
        link="/app/leave/requests", link_label="Open Leave & Requests",
    )
    seen, sent = set(), 0
    for uid in hr_user_ids(db):
        address, employee_id = user_email(db, uid)
        if not address or address.lower() in seen:
            continue
        seen.add(address.lower())
        queue(db, address, f"HR summary: {_plural(total, 'item')} pending", html, text, category="HR_SUMMARY",
              employee_id=employee_id)
        sent += 1
    return sent


def _due(now: datetime, at: str, last: Optional[date]) -> bool:
    hour, minute = parse_time(at)
    scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return last != now.date() and scheduled <= now < scheduled + GRACE


def run_due(db: Session, now: Optional[datetime] = None) -> dict:
    """Runs whichever daily email is due. Commits."""
    now = now or datetime.now()
    settings = email_settings(db)
    result = {"manager_reminders": None, "hr_summary": None}
    if not can_send(settings) or not isinstance(settings, EmailSettings):
        return result
    if settings.manager_daily_reminder and _due(now, settings.reminder_time, settings.last_manager_reminder_on):
        result["manager_reminders"] = manager_reminders(db)
        settings.last_manager_reminder_on = now.date()
    if settings.hr_daily_summary and _due(now, settings.reminder_time, settings.last_hr_summary_on):
        result["hr_summary"] = hr_summary(db)
        settings.last_hr_summary_on = now.date()
    db.commit()
    return result
