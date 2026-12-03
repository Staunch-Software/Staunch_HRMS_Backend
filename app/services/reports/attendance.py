"""Monthly attendance and LOP report from the processed attendance months."""
from typing import Optional

from sqlalchemy.orm import Session, joinedload

from app.models.attendance_month import AttendanceMonthResult
from app.models.employee import Employee
from app.services.reports.common import (
    Col, Filters, dec, full_name, month_label, new_workbook, parse_month, workbook_bytes, write_table,
)

NUMBER_COLUMNS = [
    ("calendar_days", "Calendar days", "int"),
    ("working_days", "Working days", "int"),
    ("present_days", "Present days", "number"),
    ("wfh_days", "WFH days", "number"),
    ("paid_leave_days", "Paid leave days", "number"),
    ("weekly_offs", "Weekly offs", "int"),
    ("holidays", "Holidays", "int"),
    ("late_count", "Late marks", "int"),
    ("late_lop", "Late LOP", "number"),
    ("permission_lop", "Permission LOP", "number"),
    ("absent_lop", "Absent LOP", "number"),
    ("missing_punch_lop", "Missing punch LOP", "number"),
    ("unpaid_leave_lop", "Unpaid leave LOP", "number"),
    ("notice_leave_lop", "Notice leave LOP", "number"),
    ("no_balance_lop", "No balance LOP", "number"),
    ("not_employed_days", "Not employed days", "number"),
    ("total_lop", "Total LOP", "number"),
    ("payroll_present_days", "Payroll present days", "number"),
]


def _leave_by_type(totals: dict) -> str:
    by_type = totals.get("paid_leave_by_type") or {}
    if isinstance(by_type, dict):
        return ", ".join(f"{code} {value:g}" if isinstance(value, (int, float)) else f"{code} {value}"
                         for code, value in sorted(by_type.items()) if value)
    return ""


def attendance_rows(db: Session, month: str, filters: Optional[Filters] = None) -> list[dict]:
    parse_month(month)
    filters = filters or Filters()
    query = (
        db.query(AttendanceMonthResult)
        .options(joinedload(AttendanceMonthResult.employee).joinedload(Employee.department),
                 joinedload(AttendanceMonthResult.pay_group))
        .filter(AttendanceMonthResult.month == month)
    )
    if filters.pay_group_id is not None:
        query = query.filter(AttendanceMonthResult.pay_group_id == filters.pay_group_id)
    rows = []
    for result in query.all():
        employee = result.employee
        if not filters.employee_ok(employee):
            continue
        totals = result.totals or {}
        row = {
            "employee_code": employee.employee_code, "name": full_name(employee),
            "department": employee.department.name if employee.department else "",
            "pay_group": result.pay_group.name if result.pay_group else "",
            "status": "Sent to payroll" if result.status == "SENT" else "Processed",
            "leave_by_type": _leave_by_type(totals),
        }
        for key, _, kind in NUMBER_COLUMNS:
            value = totals.get(key)
            if value is None and key in ("present_days", "paid_leave_days"):
                value = getattr(result, key)
            if value is None and key == "total_lop":
                value = result.lop_days
            row[key] = int(dec(value)) if kind == "int" else float(dec(value))
        rows.append(row)
    rows.sort(key=lambda r: r["employee_code"])
    return rows


def attendance_workbook(db: Session, month: str, filters: Optional[Filters] = None) -> tuple[bytes, int]:
    first, _ = parse_month(month)
    rows = attendance_rows(db, month, filters)
    columns = [Col("employee_code", "Employee code"), Col("name", "Name"), Col("department", "Department"),
               Col("pay_group", "Pay group")]
    columns += [Col(key, header, kind, total=key not in ("calendar_days",)) for key, header, kind in NUMBER_COLUMNS]
    columns += [Col("leave_by_type", "Paid leave by type"), Col("status", "Status")]
    wb = new_workbook()
    write_table(wb, "Attendance & LOP", columns, rows, heading=f"Monthly attendance and LOP - {month_label(first)}",
                notes=["From the processed attendance month (Attendance > Monthly Summary)."], freeze_cols=2)
    return workbook_bytes(wb), len(rows)
