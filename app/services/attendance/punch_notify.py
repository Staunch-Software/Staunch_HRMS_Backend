"""In-app notifications for mobile punches: a FLAGGED punch (employee and
HR users) and HR's approve / reject decision (employee). Guarded: never
fails the punch upload or the review."""
from typing import Optional

from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.mobile_attendance import PUNCH_IN, MobilePunch
from app.services.notifications import guarded, hr_user_ids, notify_users, user_id_for_employee
from app.services.reporting import employee_full_name

TYPE_FLAGGED = "MOBILE_PUNCH_FLAGGED"
TYPE_APPROVED = "MOBILE_PUNCH_APPROVED"
TYPE_REJECTED = "MOBILE_PUNCH_REJECTED"
LINK_EMPLOYEE = "/portal/attendance"
LINK_HR = "/app/attendance/mobile-punches"


def _label(punch: MobilePunch) -> str:
    return "check-in" if punch.punch_type == PUNCH_IN else "check-out"


def _when(punch: MobilePunch) -> str:
    return f"{punch.punch_time:%H:%M} on {punch.punch_time:%d %b %Y}"


def flagged(db: Session, punch: MobilePunch, employee: Employee) -> None:
    with guarded(db, TYPE_FLAGGED):
        reason = punch.reason or "needs a check"
        notify_users(db, [user_id_for_employee(db, employee.id)], TYPE_FLAGGED,
                     f"Your {_label(punch)} at {punch.punch_time:%H:%M} is waiting for HR review",
                     f"Your {_label(punch)} at {_when(punch)} is waiting for HR review: {reason}", LINK_EMPLOYEE)
        name = employee_full_name(employee) or employee.employee_code
        notify_users(db, hr_user_ids(db), TYPE_FLAGGED,
                     f"Mobile {_label(punch)} flagged: {name} ({employee.employee_code})",
                     f"{_label(punch).capitalize()} at {_when(punch)}: {reason}", LINK_HR)


def decided(db: Session, punch: MobilePunch, approved: bool, note: Optional[str] = None) -> None:
    kind = TYPE_APPROVED if approved else TYPE_REJECTED
    with guarded(db, kind):
        verb = "approved" if approved else "rejected"
        message = (f"HR {verb} your {_label(punch)} at {_when(punch)}."
                   + (" It now counts in your attendance." if approved else " It does not count in your attendance."))
        if note:
            message += f" Note: {note}"
        notify_users(db, [user_id_for_employee(db, punch.employee_id)], kind,
                     f"Your {_label(punch)} at {punch.punch_time:%H:%M} was {verb}", message, LINK_EMPLOYEE)
