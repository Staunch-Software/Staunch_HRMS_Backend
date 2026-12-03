"""ESIC monthly contribution upload (Excel) for a wage month, in the column
order of the ESIC portal's MC template, with the reason-code list on a
second sheet. Rows: employees with employee ESI deducted in the month's runs.

    No. of days   paid days of the month (capped at the days in the month)
    Total wages   ESI wages on the run line (gross when the line has none),
                  whole rupees
    Reason code   2 (left service) with the last working day for a leaver in
                  the month, 1 (on leave) for zero paid days, else 0"""
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy.orm import Session

from app.services.payroll_engine.pay_group_runner import resolve_pay_profile
from app.services.payroll_engine.statutory.esi import get_active_esi_config
from app.services.reports.common import (
    IP_RE, Col, Filters, collect_pay, dec, full_name, new_workbook, parse_month, rupees, runs_for_month,
    statutory_codes, workbook_bytes, write_table,
)

DEFAULT_CEILING = 21000

REASON_CODES = [
    (0, "Without Reason"),
    (1, "On Leave"),
    (2, "Left Service"),
    (3, "Retired"),
    (4, "Out of Coverage"),
    (5, "Expired"),
    (6, "Non Implemented area"),
    (7, "Compliance by Immediate Employer"),
    (8, "Suspension of work"),
    (9, "Strike/Lockout"),
    (10, "Retrenchment"),
    (11, "No Work"),
    (12, "Doesnt Belong To This Employer"),
    (13, "Duplicate IP"),
]
LAST_DAY_REQUIRED = {2, 3, 5, 10}
HEADERS = [
    "IP Number (10 Digits)",
    "IP Name( Only Alphabets and Space )",
    "No of Days for which wages paid/payable during the month",
    "Total Monthly Wages",
    "Reason Code for Zero workings days(numeric only; provide 0 for all other reasons)",
    "Last Working Day( Format DD/MM/YYYY or DD-MM-YYYY)",
]


@dataclass
class ESIRow:
    employee_id: int
    employee_code: str
    ip_number: str
    name: str
    days: int
    wages: int
    reason_code: int
    last_working_day: Optional[str]
    employee_esi: float
    employer_esi: float


@dataclass
class ESIResult:
    month: str
    rows: list[ESIRow] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    ceiling: float = DEFAULT_CEILING

    def totals(self) -> dict:
        return {"days": sum(r.days for r in self.rows), "wages": sum(r.wages for r in self.rows),
                "employee_esi": round(sum(r.employee_esi for r in self.rows), 2),
                "employer_esi": round(sum(r.employer_esi for r in self.rows), 2)}


def _problem(row: ESIRow, severity: str, code: str, message: str) -> dict:
    return {"employee_id": row.employee_id, "employee_code": row.employee_code, "name": row.name,
            "severity": severity, "code": code, "message": message}


def build_esi(db: Session, month: str, filters: Optional[Filters] = None) -> ESIResult:
    first, last = parse_month(month)
    filters = filters or Filters()
    selection = runs_for_month(db, first, last, filters.pay_group_id)
    codes = statutory_codes(db)
    config = get_active_esi_config(db, last)
    ceiling = dec(config.wage_eligibility_threshold) if config is not None else dec(DEFAULT_CEILING)
    result = ESIResult(month=month, warnings=list(selection.warnings), ceiling=float(ceiling))
    if config is None:
        result.warnings.append(f"No active ESI config: the Rs {DEFAULT_CEILING:,} wage ceiling was used for checks.")
    if not selection.runs:
        result.warnings.append("No calculated or approved payroll run ends in this month.")

    days_in_month = (last - first).days + 1
    for pay in collect_pay(db, selection.runs, filters):
        employee_esi = pay.amount(codes.esi_ee, "Deduction")
        if employee_esi <= 0:
            continue
        employee = pay.employee
        wages = pay.esi_wages if pay.esi_wages is not None and pay.esi_wages > 0 else pay.gross
        days = min(rupees(pay.paid_days), days_in_month)
        left = employee.date_of_leaving is not None and first <= employee.date_of_leaving <= last
        reason = 2 if left else (1 if days == 0 else 0)
        row = ESIRow(
            employee_id=employee.id, employee_code=employee.employee_code,
            ip_number=(employee.esi_number or "").strip(), name=full_name(employee).upper(),
            days=days, wages=rupees(wages), reason_code=reason,
            last_working_day=employee.date_of_leaving.strftime("%d/%m/%Y") if left else None,
            employee_esi=float(employee_esi), employer_esi=float(pay.amount(codes.esi_er, "EmployerCost")),
        )
        result.rows.append(row)
        if not row.ip_number:
            result.problems.append(_problem(row, "error", "ip_missing", "ESI IP number is missing."))
        elif not IP_RE.match(row.ip_number):
            result.problems.append(_problem(row, "error", "ip_invalid", "ESI IP number must be 10 digits."))
        if dec(row.wages) > ceiling:
            result.problems.append(_problem(
                row, "warning", "above_ceiling",
                f"Wages {row.wages:,} are above the ESI ceiling of {ceiling:,.0f}; allowed only while the "
                "contribution period that covered the employee continues."))
        profile = resolve_pay_profile(db, employee.id, last)
        if employee.esi_applicable is False and not (profile is not None and profile.esi_applicable):
            result.problems.append(_problem(row, "warning", "not_applicable",
                                            "ESI was deducted but the employee is not marked ESI applicable."))
        if not row.name:
            result.problems.append(_problem(row, "error", "name_missing", "IP name is missing."))
    return result


def esi_workbook(result: ESIResult) -> bytes:
    wb = new_workbook()
    columns = [Col("ip", HEADERS[0], "text"), Col("name", HEADERS[1]), Col("days", HEADERS[2], "int"),
               Col("wages", HEADERS[3], "int"), Col("reason", HEADERS[4], "int"), Col("last_day", HEADERS[5], "text")]
    rows = [{"ip": r.ip_number, "name": r.name, "days": r.days, "wages": r.wages, "reason": r.reason_code,
             "last_day": r.last_working_day} for r in result.rows]
    ws = write_table(wb, "Sheet1", columns, rows, totals=False)
    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 32
    for letter in "CDEF":
        ws.column_dimensions[letter].width = 22
    codes = [{"code": code, "reason": reason,
              "note": "Last working day required" if code in LAST_DAY_REQUIRED else ""}
             for code, reason in REASON_CODES]
    write_table(wb, "Reason codes", [Col("code", "Reason code", "int"), Col("reason", "Reason"),
                                     Col("note", "Note")], codes, totals=False)
    return workbook_bytes(wb)
