"""Leave register: applications overlapping a date range (with status, days
and who acted on them) and each employee's balance per leave type at the end
of the range."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Optional

from sqlalchemy.orm import Session, joinedload

from app.models.employee import Employee
from app.models.leave import (
    ENTRY_ADJUSTMENT, ENTRY_CARRY_FORWARD, ENTRY_CREDIT, ENTRY_LAPSE, ENTRY_LATE_DEBIT, ENTRY_LEAVE_DEBIT,
    ENTRY_REVERSAL, LeaveApplication, LeaveLedger, LeaveType,
)
from app.models.user import AdminUser
from app.services.leave.balance import leave_year_for
from app.services.reports.common import (
    ZERO, Col, Filters, ReportError, dec, full_name, new_workbook, workbook_bytes, write_table,
)

STATUS_LABELS = {"PENDING_MANAGER": "Pending with manager", "PENDING_HR": "Pending with HR",
                 "APPROVED": "Approved", "REJECTED": "Rejected", "CANCELLED": "Cancelled"}


def _when(value: Optional[datetime]) -> Optional[str]:
    return value.strftime("%d-%m-%Y %H:%M") if value else None


def application_rows(db: Session, date_from: date, date_to: date, filters: Filters) -> list[dict]:
    apps = (
        db.query(LeaveApplication)
        .options(joinedload(LeaveApplication.employee).joinedload(Employee.department),
                 joinedload(LeaveApplication.leave_type), joinedload(LeaveApplication.manager))
        .filter(LeaveApplication.from_date <= date_to, LeaveApplication.to_date >= date_from)
        .order_by(LeaveApplication.from_date, LeaveApplication.id)
        .all()
    )
    user_ids = {uid for a in apps for uid in (a.manager_action_by, a.hr_action_by) if uid}
    users = dict(db.query(AdminUser.id, AdminUser.username).filter(AdminUser.id.in_(user_ids))) if user_ids else {}
    rows = []
    for app in apps:
        employee = app.employee
        if not filters.employee_ok(employee):
            continue
        rows.append({
            "employee_code": employee.employee_code, "name": full_name(employee),
            "department": employee.department.name if employee.department else "",
            "leave_type": app.leave_type.code if app.leave_type else "",
            "from_date": app.from_date, "to_date": app.to_date, "days": float(dec(app.days)),
            "status": STATUS_LABELS.get(app.status, app.status),
            "applied_on": _when(app.created_at), "manager": full_name(app.manager) if app.manager else "",
            "manager_action": users.get(app.manager_action_by, ""),
            "manager_action_at": _when(app.manager_action_at),
            "hr_action": users.get(app.hr_action_by, ""), "hr_action_at": _when(app.hr_action_at),
            "approver": users.get(app.hr_action_by) or users.get(app.manager_action_by) or "",
            "reason": app.reason or "",
        })
    return rows


def balance_rows(db: Session, as_of: date, filters: Filters) -> tuple[list[dict], int]:
    """Ledger totals per employee and leave type for the leave year of
    `as_of`, counting entries recorded up to that day (all of them when it
    is today or later)."""
    year = leave_year_for(db, as_of)
    query = db.query(LeaveLedger.employee_id, LeaveLedger.leave_type_id, LeaveLedger.entry_type, LeaveLedger.days,
                     LeaveLedger.created_at).filter(LeaveLedger.leave_year == year)
    sums: dict[tuple[int, int], dict[str, object]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    cutoff = datetime.combine(as_of + timedelta(days=1), time.min)
    check_cutoff = as_of < date.today()
    for employee_id, type_id, entry_type, days, created_at in query:
        if check_cutoff and created_at is not None and created_at.replace(tzinfo=None) >= cutoff:
            continue
        sums[(employee_id, type_id)][entry_type] += dec(days)
    if not sums:
        return [], year
    employees = {e.id: e for e in db.query(Employee).options(joinedload(Employee.department))
                 .filter(Employee.id.in_({k[0] for k in sums}))}
    types = {t.id: t for t in db.query(LeaveType)}
    rows = []
    for (employee_id, type_id), entries in sums.items():
        employee = employees.get(employee_id)
        if not filters.employee_ok(employee):
            continue
        credited = entries[ENTRY_CREDIT] + entries[ENTRY_CARRY_FORWARD]
        used = -(entries[ENTRY_LEAVE_DEBIT] + entries[ENTRY_LATE_DEBIT])
        adjusted = entries[ENTRY_ADJUSTMENT] + entries[ENTRY_REVERSAL] + entries[ENTRY_LAPSE]
        leave_type = types.get(type_id)
        rows.append({
            "employee_code": employee.employee_code, "name": full_name(employee),
            "department": employee.department.name if employee.department else "",
            "leave_type": leave_type.code if leave_type else str(type_id),
            "sort": leave_type.sort_order if leave_type else 0,
            "carried_forward": float(entries[ENTRY_CARRY_FORWARD]), "credited": float(entries[ENTRY_CREDIT]),
            "used": float(used), "adjusted": float(adjusted),
            "balance": float(credited - used + adjusted),
        })
    rows.sort(key=lambda r: (r["employee_code"], r["sort"], r["leave_type"]))
    return rows, year


def leave_workbook(db: Session, date_from: date, date_to: date, filters: Optional[Filters] = None) -> tuple[bytes, int]:
    if date_to < date_from:
        raise ReportError("date_to must be on or after date_from")
    filters = filters or Filters()
    apps = application_rows(db, date_from, date_to, filters)
    balances, year = balance_rows(db, date_to, filters)
    span = f"{date_from:%d %b %Y} to {date_to:%d %b %Y}"
    wb = new_workbook()
    write_table(wb, "Applications", [
        Col("employee_code", "Employee code"), Col("name", "Name"), Col("department", "Department"),
        Col("leave_type", "Leave type"), Col("from_date", "From", "date"), Col("to_date", "To", "date"),
        Col("days", "Days", "number", total=True), Col("status", "Status"), Col("applied_on", "Applied on"),
        Col("manager", "Manager"), Col("manager_action", "Manager action by"),
        Col("manager_action_at", "Manager action at"), Col("hr_action", "HR action by"),
        Col("hr_action_at", "HR action at"), Col("approver", "Approved/decided by"), Col("reason", "Reason"),
    ], apps, heading=f"Leave register - {span}", notes=["Applications that overlap the period, every status."],
        freeze_cols=2)
    write_table(wb, "Balances", [
        Col("employee_code", "Employee code"), Col("name", "Name"), Col("department", "Department"),
        Col("leave_type", "Leave type"), Col("carried_forward", "Carried forward", "number", True),
        Col("credited", "Credited", "number", True), Col("used", "Used", "number", True),
        Col("adjusted", "Adjusted / lapsed", "number", True), Col("balance", "Balance", "number", True),
    ], balances, heading=f"Leave balances on {date_to:%d %b %Y} (leave year {year})", freeze_cols=2)
    return workbook_bytes(wb), len(apps)
