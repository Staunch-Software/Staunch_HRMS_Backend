"""Team leave calendar: for each person and day in a range, approved and
pending leave (with half days), WFH, permissions, holidays and weekly offs."""
import calendar as pycal
from datetime import date, timedelta
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.leave import (
    HALF_FULL,
    PENDING_STATUSES,
    STATUS_APPROVED,
    LeaveApplication,
    PermissionRequest,
)
from app.models.wfh import WfhRequest
from app.services.leave.calendar import holidays_between, is_weekly_off, policy_for_location, saturday_off_choices
from app.services.reporting import department_member_ids, employee_full_name

MAX_DAYS = 62
SHOWN_STATUSES = (STATUS_APPROVED, *PENDING_STATUSES)


class CalendarRangeError(ValueError):
    pass


def month_range(month: str) -> tuple[date, date]:
    try:
        year, number = (int(part) for part in month.split("-"))
        first = date(year, number, 1)
    except (ValueError, TypeError) as exc:
        raise CalendarRangeError("month must be YYYY-MM") from exc
    return first, date(year, number, pycal.monthrange(year, number)[1])


def resolve_range(month: Optional[str], date_from: Optional[date], date_to: Optional[date],
                  today: date) -> tuple[date, date]:
    if date_from or date_to:
        start, end = date_from or date_to, date_to or date_from
        if end < start:
            raise CalendarRangeError("to must be on or after from")
        if (end - start).days + 1 > MAX_DAYS:
            raise CalendarRangeError(f"The range can be at most {MAX_DAYS} days")
        return start, end
    return month_range(month or today.strftime("%Y-%m"))


def team_ids(db: Session, manager_employee_id: int) -> list[int]:
    """Department members plus direct reports, Active only, excluding the manager."""
    ids = set(department_member_ids(db, manager_employee_id))
    ids |= {row[0] for row in db.query(Employee.id).filter(Employee.reporting_manager_id == manager_employee_id)}
    ids.discard(manager_employee_id)
    if not ids:
        return []
    rows = db.query(Employee.id).filter(Employee.id.in_(ids), Employee.status == "Active")
    return [row[0] for row in rows]


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


def _status(value: str) -> str:
    return "APPROVED" if value == STATUS_APPROVED else "PENDING"


def _leave_half(app: LeaveApplication, day: date) -> str:
    if app.from_date == app.to_date:
        return app.from_half if app.from_half != HALF_FULL else app.to_half
    if day == app.from_date:
        return app.from_half
    if day == app.to_date:
        return app.to_half
    return HALF_FULL


def _in_range(model, start_col, end_col, ids, start: date, end: date, db: Session):
    return (db.query(model)
            .filter(model.employee_id.in_(ids), model.status.in_(SHOWN_STATUSES), start_col <= end, end_col >= start)
            .order_by(model.id).all())


def build(db: Session, employees: Iterable[Employee], start: date, end: date, today: Optional[date] = None) -> dict:
    employees = sorted(employees, key=lambda e: ((employee_full_name(e) or "").lower(), e.employee_code))
    ids = [e.id for e in employees]
    days = _days(start, end)
    cells: dict[int, dict[date, list]] = {e.id: {} for e in employees}

    def add(employee_id: int, day: date, entry: dict) -> None:
        if start <= day <= end:
            cells[employee_id].setdefault(day, []).append(entry)

    location_cache: dict[Optional[int], tuple] = {}
    for employee in employees:
        location_id = employee.work_location_id
        if location_id not in location_cache:
            location_cache[location_id] = (
                policy_for_location(db, location_id), holidays_between(db, start, end, location_id),
                saturday_off_choices(db, location_id, start, end),
            )
        policy, holidays, saturday_offs = location_cache[location_id]
        for day in days:
            holiday = holidays.get(day)
            if holiday is not None:
                add(employee.id, day, {"kind": "HOLIDAY", "label": holiday.name, "name": holiday.name})
            elif is_weekly_off(policy, day, saturday_offs):
                add(employee.id, day, {"kind": "WEEKLY_OFF", "label": "Off", "name": "Weekly off"})

    if ids:
        for app in _in_range(LeaveApplication, LeaveApplication.from_date, LeaveApplication.to_date, ids, start, end,
                             db):
            code = app.leave_type.code if app.leave_type else "LV"
            name = app.leave_type.name if app.leave_type else "Leave"
            for day in _days(max(app.from_date, start), min(app.to_date, end)):
                add(app.employee_id, day, {"kind": "LEAVE", "status": _status(app.status), "label": code, "name": name,
                                           "half": _leave_half(app, day), "request_id": app.id})
        for wfh in _in_range(WfhRequest, WfhRequest.from_date, WfhRequest.to_date, ids, start, end, db):
            for day in _days(max(wfh.from_date, start), min(wfh.to_date, end)):
                add(wfh.employee_id, day, {"kind": "WFH", "status": _status(wfh.status), "label": "WFH",
                                           "name": "Work from home", "half": wfh.half, "request_id": wfh.id})
        for permission in _in_range(PermissionRequest, PermissionRequest.date, PermissionRequest.date, ids, start, end,
                                    db):
            span = f"{permission.from_time:%H:%M}-{permission.to_time:%H:%M}"
            add(permission.employee_id, permission.date,
                {"kind": "PERMISSION", "status": _status(permission.status), "label": "P", "name": "Permission",
                 "detail": span, "request_id": permission.id})

    return {
        "date_from": start, "date_to": end, "today": today,
        "days": [{"date": d, "weekday": d.strftime("%a")} for d in days],
        "people": [
            {
                "employee_id": e.id, "employee_code": e.employee_code, "name": employee_full_name(e) or e.employee_code,
                "department": e.department.name if e.department else None,
                "days": [{"date": d, "entries": entries} for d, entries in sorted(cells[e.id].items())],
            }
            for e in employees
        ],
    }
