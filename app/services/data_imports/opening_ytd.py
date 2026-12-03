"""Opening salary and TDS import: for the financial year in which the
system goes live, the gross salary paid and TDS deducted before it, up to a
month. Stored on the employee's tax declaration (opening_gross, opening_tds,
opening_through) and counted by the monthly TDS projection and Form 24Q
Annexure II as salary already paid (app.services.payroll_engine.statutory.tds)."""
import calendar
import re
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.payroll_run import PayrollRun, PayrollRunLineItem
from app.models.statutory import EmployeeTaxDeclaration
from app.services.data_imports.common import (
    APPLY_ACTIONS, NEW, SKIPPED, UNCHANGED, UPDATE, Column, RowPlan, blank, employees_by_code, find_employee,
    fmt_amount, full_name, parse_amount, read_rows, parse_month, text, write_workbook,
)
from app.services.payroll_engine.statutory.tds import REGIMES, YTD_RUN_STATUSES, financial_year_for, get_declaration

KIND = "opening-ytd"
TITLE = "Opening salary and TDS"
COLUMNS = [
    Column("employee_code", "Employee ID", True, ("Emp ID", "Emp Code", "Employee Code"), 14),
    Column("name", "Employee Name", False, ("Name",), 28),
    Column("financial_year", "Financial Year", True, ("FY",), 14),
    Column("paid_up_to", "Paid Up To", True, ("Up To", "Up To Month", "Through"), 13),
    Column("gross", "Gross Salary Paid", False, ("Gross Paid", "Gross", "Gross Salary"), 18),
    Column("tds", "TDS Deducted", False, ("TDS", "TDS Paid", "Income Tax Deducted"), 14),
    Column("regime", "Tax Regime", False, ("Regime",), 12),
]
GUIDE = [
    ("Employee ID", "Yes", "Must already exist (import the employee master first)", "STEMP0101"),
    ("Employee Name", "No", "For reference only, not read", "Arun Kumar"),
    ("Financial Year", "Yes", "April to March, written like 2026-27", "2026-27"),
    ("Paid Up To", "Yes", "Last month paid outside this system, YYYY-MM. The system's own payroll starts the "
                          "month after", "2026-11"),
    ("Gross Salary Paid", "No", "Total gross salary paid from April up to that month, rupees. Blank row = skipped",
     "240000"),
    ("TDS Deducted", "No", "Total income tax (TDS) deducted in the same months, rupees", "12000"),
    ("Tax Regime", "No", "New or Old. Blank keeps the employee's current choice (New if none)", "New"),
]
INSTRUCTIONS = [
    "Opening salary and TDS: what each employee was paid this financial year before payroll moved to this system.",
    "Take the figures from the payroll you ran outside the system (salary register / Form 24Q).",
    "The monthly TDS calculation counts them as already paid, so the remaining tax is spread over the remaining months.",
    "Leave both amounts blank to skip an employee. Uploading the same file again changes nothing.",
]
FY_PATTERN = re.compile(r"^(\d{4})-(\d{2})$")


def _fy_bounds(financial_year: str) -> Optional[tuple[date, date]]:
    match = FY_PATTERN.match(financial_year or "")
    if not match:
        return None
    start = int(match.group(1))
    if (start + 1) % 100 != int(match.group(2)):
        return None
    return date(start, 4, 1), date(start + 1, 3, 31)


def _month_end(first: date) -> date:
    return first.replace(day=calendar.monthrange(first.year, first.month)[1])


def _dec(value) -> Optional[Decimal]:
    return Decimal(str(value)).quantize(Decimal("0.01")) if value is not None else None


def read(db: Session, content: bytes) -> list[tuple[int, dict]]:
    return read_rows(content, COLUMNS)[0]


def build_template(db: Session) -> tuple[bytes, str]:
    today = date.today()
    fy = financial_year_for(today)
    first = today.replace(day=1)
    previous_month = (date(first.year - 1, 12, 1) if first.month == 1 else first.replace(month=first.month - 1))
    employees = (
        db.query(Employee).filter(Employee.status == "Active", Employee.payroll_exempt.is_(False))
        .order_by(Employee.employee_code).all()
    )
    declarations = {d.employee_id: d for d in db.query(EmployeeTaxDeclaration)
                    .filter(EmployeeTaxDeclaration.financial_year == fy)}
    rows = []
    for employee in employees:
        declaration = declarations.get(employee.id)
        through = declaration.opening_through if declaration and declaration.opening_through else previous_month
        rows.append([
            employee.employee_code, full_name(employee), fy, f"{through:%Y-%m}",
            float(declaration.opening_gross) if declaration and declaration.opening_gross is not None else None,
            float(declaration.opening_tds) if declaration and declaration.opening_tds is not None else None,
            declaration.regime_choice if declaration else None,
        ])
    content = write_workbook(TITLE, COLUMNS, rows, INSTRUCTIONS, GUIDE)
    return content, f"opening_salary_tds_FY{fy}.xlsx"


def _runs_in_opening(db: Session, employee_id: int, start: date, through: date) -> int:
    return (
        db.query(PayrollRunLineItem)
        .join(PayrollRun, PayrollRun.id == PayrollRunLineItem.payroll_run_id)
        .filter(PayrollRunLineItem.employee_id == employee_id, PayrollRunLineItem.status == "Included",
                PayrollRun.status.in_(YTD_RUN_STATUSES), PayrollRun.period_end >= start,
                PayrollRun.period_end <= through)
        .count()
    )


def plan(db: Session, rows: list[tuple[int, dict]]) -> list[RowPlan]:
    employees = employees_by_code(db)
    seen: set = set()
    plans = []
    for row_number, cells in rows:
        item = RowPlan(row_number, text(cells.get("employee_code")), text(cells.get("name")))
        plans.append(item)
        if blank(cells.get("gross")) and blank(cells.get("tds")) and blank(cells.get("regime")):
            item.action = SKIPPED
            item.warnings.append("Nothing entered; row skipped.")
            continue
        employee = find_employee(item, employees, seen)
        financial_year = text(cells.get("financial_year"))
        bounds = _fy_bounds(financial_year)
        if financial_year is None:
            item.fail("Financial Year is required.")
        elif bounds is None:
            item.fail(f"Financial Year '{financial_year}' must look like 2026-27.")
        month = parse_month(cells.get("paid_up_to"), "Paid Up To", item)
        has_amounts = not (blank(cells.get("gross")) and blank(cells.get("tds")))
        if has_amounts and month is None and blank(cells.get("paid_up_to")):
            item.fail("Paid Up To is required with the amounts.")
        if bounds and month and not bounds[0] <= month <= bounds[1]:
            item.fail(f"Paid Up To {month:%Y-%m} is outside FY {financial_year} (April to March).")
        gross = parse_amount(cells.get("gross"), "Gross Salary Paid", item)
        tds = parse_amount(cells.get("tds"), "TDS Deducted", item)
        regime_text = text(cells.get("regime"))
        regime = None
        if regime_text is not None:
            regime = next((r for r in REGIMES if r.lower() == regime_text.lower()), None)
            if regime is None:
                item.fail(f"Tax Regime: use New or Old, not '{regime_text}'.")
        if item.errors or employee is None:
            continue

        if has_amounts:
            gross = gross if gross is not None else Decimal("0.00")
            tds = tds if tds is not None else Decimal("0.00")
            through = _month_end(month)
        else:
            through = None
        declaration = get_declaration(db, employee.id, financial_year)
        target = {"opening_gross": gross, "opening_tds": tds, "opening_through": through} if has_amounts else {}
        if regime:
            target["regime_choice"] = regime
        current = {
            "opening_gross": _dec(declaration.opening_gross) if declaration else None,
            "opening_tds": _dec(declaration.opening_tds) if declaration else None,
            "opening_through": declaration.opening_through if declaration else None,
            "regime_choice": declaration.regime_choice if declaration else "New",
        }
        changes = []
        for key, value in target.items():
            if current[key] != value:
                if key == "opening_through":
                    old = f"{current[key]:%Y-%m}" if current[key] else "none"
                    changes.append(f"Paid up to {old} -> {value:%Y-%m}")
                elif key == "regime_choice":
                    changes.append(f"Regime {current[key]} -> {value}")
                else:
                    label = "Gross paid" if key == "opening_gross" else "TDS deducted"
                    changes.append(f"{label} {fmt_amount(current[key])} -> {fmt_amount(value)}")
        if not changes:
            item.action = UNCHANGED
            item.changes.append("Already saved")
            continue
        item.action = UPDATE if declaration is not None else NEW
        item.changes = changes
        if has_amounts and tds > gross:
            item.warnings.append("TDS is more than the gross salary; check the figures.")
        if has_amounts and employee.date_of_joining and employee.date_of_joining > through:
            item.warnings.append(f"Joined on {employee.date_of_joining:%d-%m-%Y}, after the opening period.")
        if has_amounts and _runs_in_opening(db, employee.id, bounds[0], through):
            item.warnings.append("Approved payroll runs in these months are ignored for TDS; the opening figures "
                                 "replace them.")
        item.data = {"employee_id": employee.id, "financial_year": financial_year, "target": target}
    return plans


def apply(db: Session, plans: list[RowPlan], user) -> dict:
    saved = 0
    for item in plans:
        if item.action not in APPLY_ACTIONS:
            continue
        declaration = get_declaration(db, item.data["employee_id"], item.data["financial_year"])
        if declaration is None:
            declaration = EmployeeTaxDeclaration(employee_id=item.data["employee_id"],
                                                 financial_year=item.data["financial_year"], regime_choice="New",
                                                 declared_investments={})
            db.add(declaration)
        for key, value in item.data["target"].items():
            setattr(declaration, key, value)
        saved += 1
    db.flush()
    return {"saved": saved}
