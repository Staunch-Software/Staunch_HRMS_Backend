"""Opening leave balance import: one row per employee, one column per paid
leave type holding the balance the employee should have now. The difference
from the current balance is posted as an ADJUSTMENT, after the year's credits
up to today are written (credit_year: yearly, accrual and tiered monthly
credits, each written once), so a later credit run does not count them
twice.

A MONTHLY_TIERED type whose tier for this month has no carry forward (CL for
staff under 1 year) is left alone: its balance is only this month's credit
and any extra days would never lapse."""
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.leave import LeaveType
from app.services.data_imports.common import (
    APPLY_ACTIONS, NEW, SKIPPED, UNCHANGED, Column, ImportFileError, RowPlan, blank, employees_by_code,
    find_employee, fmt_amount, full_name, norm, parse_amount, read_rows, text, write_workbook,
)
from app.services.leave import balance as ledger
from app.services.leave import tiers

KIND = "leave-opening"
TITLE = "Opening leave balances"
BASE_COLUMNS = [
    Column("employee_code", "Employee ID", True, ("Emp ID", "Emp Code", "Employee Code"), 14),
    Column("name", "Employee Name", False, ("Name",), 28),
]
INSTRUCTIONS = [
    "Opening leave balances: the leave each employee has left today, one column per leave type.",
    "The sheet comes filled with the balances in the system now. Change only the cells that are wrong.",
    "On upload the system first adds this year's leave credits up to today, then posts the difference as an adjustment "
    "('Opening balance from Excel').",
    "A blank cell leaves that leave type alone. Uploading the same file again changes nothing.",
    "Casual Leave for staff with under 1 year of service is only the current month's credit and cannot be set here.",
]


def leave_types(db: Session) -> list[LeaveType]:
    return (db.query(LeaveType).filter(LeaveType.is_active.is_(True), LeaveType.is_paid.is_(True))
            .order_by(LeaveType.sort_order, LeaveType.code).all())


def _field(leave_type: LeaveType) -> str:
    return f"type_{leave_type.id}"


def _matcher(types: list[LeaveType]):
    keys = {}
    for leave_type in types:
        for label in (leave_type.code, leave_type.name):
            keys[norm(label)] = _field(leave_type)
            keys[norm(f"{label} balance")] = _field(leave_type)
    return lambda heading: keys.get(norm(heading))


def _locked(leave_type: LeaveType, employee: Employee, today: date) -> bool:
    if not ledger.is_tiered(leave_type) or employee.date_of_joining is None:
        return False
    tier = tiers.employee_tier(leave_type, employee.date_of_joining, today.replace(day=1))
    return tier is None or not tier.carry_forward


def _current_balances(db: Session, employees: list[Employee], types: list[LeaveType], year: int,
                      today: date) -> dict[tuple[int, int], Decimal]:
    """Balances as they will be once the credits up to today are written:
    computed inside a savepoint that is rolled back."""
    savepoint = db.begin_nested()
    try:
        ledger.credit_year(db, year, as_of=today, employee_ids=[e.id for e in employees])
        return {(e.id, t.id): ledger.balance(db, e.id, t.id, year) for e in employees for t in types}
    finally:
        savepoint.rollback()


def read(db: Session, content: bytes) -> list[tuple[int, dict]]:
    types = leave_types(db)
    rows, headings = read_rows(content, BASE_COLUMNS, extra_matcher=_matcher(types))
    if not any(_field(t) in headings for t in types):
        codes = ", ".join(t.code for t in types)
        raise ImportFileError(f"No leave type column found. Use the leave type codes as headings: {codes}.")
    return rows


def build_template(db: Session) -> tuple[bytes, str]:
    today = date.today()
    year = ledger.leave_year_for(db, today)
    types = leave_types(db)
    employees = db.query(Employee).filter(Employee.status == "Active").order_by(Employee.employee_code).all()
    balances = _current_balances(db, employees, types, year, today)
    columns = BASE_COLUMNS + [Column(_field(t), f"{t.code} Balance", False, (), 13) for t in types]
    rows = [[e.employee_code, full_name(e)] + [float(balances[(e.id, t.id)]) for t in types] for e in employees]
    guide = [
        ("Employee ID", "Yes", "Must already exist (import the employee master first)", "STEMP0101"),
        ("Employee Name", "No", "For reference only, not read", "Arun Kumar"),
    ] + [(f"{t.code} Balance", "No", f"{t.name} days left today; half days as .5. Blank = leave alone", "4.5")
         for t in types]
    content = write_workbook(TITLE, columns, rows, INSTRUCTIONS, guide)
    return content, f"leave_balances_{year}.xlsx"


def plan(db: Session, rows: list[tuple[int, dict]]) -> list[RowPlan]:
    today = date.today()
    year = ledger.leave_year_for(db, today)
    types = leave_types(db)
    employees = employees_by_code(db)
    seen: set = set()
    plans: list[RowPlan] = []
    found: list[tuple[RowPlan, Employee, dict]] = []
    for row_number, cells in rows:
        item = RowPlan(row_number, text(cells.get("employee_code")), text(cells.get("name")))
        plans.append(item)
        entered = {t.id: cells.get(_field(t)) for t in types if not blank(cells.get(_field(t)))}
        if not entered:
            item.action = SKIPPED
            item.warnings.append("No balances entered; row skipped.")
            continue
        employee = find_employee(item, employees, seen)
        targets = {}
        for leave_type in types:
            if leave_type.id in entered:
                value = parse_amount(entered[leave_type.id], f"{leave_type.code} Balance", item)
                if value is not None and value * 2 != int(value * 2):
                    item.fail(f"{leave_type.code} Balance {value} must be in half days (e.g. 3 or 3.5).")
                targets[leave_type.id] = value
        if not item.errors and employee is not None:
            found.append((item, employee, targets))

    balances = _current_balances(db, [e for _, e, _ in found], types, year, today) if found else {}
    by_id = {t.id: t for t in types}
    for item, employee, targets in found:
        deltas = {}
        for type_id, target in targets.items():
            leave_type = by_id[type_id]
            current = balances[(employee.id, type_id)]
            if target == current:
                continue
            if _locked(leave_type, employee, today):
                item.warnings.append(f"{leave_type.code}: under 1 year of service the balance is this month's "
                                     f"credit only ({fmt_amount(current)}); {fmt_amount(target)} not applied.")
                continue
            deltas[type_id] = {"days": str(target - current), "target": str(target)}
            item.changes.append(f"{leave_type.code} {fmt_amount(current)} -> {fmt_amount(target)}")
        if employee.status != "Active":
            item.warnings.append(f"Employee is {employee.status}.")
        if not deltas:
            item.action = UNCHANGED
            if not item.changes:
                item.changes.append("Balances already match")
            continue
        item.action = NEW
        item.data = {"employee_id": employee.id, "year": year, "deltas": deltas}
    return plans


def apply(db: Session, plans: list[RowPlan], user) -> dict:
    todo = [p for p in plans if p.action in APPLY_ACTIONS]
    if not todo:
        return {"saved": 0, "entries": 0}
    year = todo[0].data["year"]
    ledger.credit_year(db, year, employee_ids=[p.data["employee_id"] for p in todo],
                       created_by=getattr(user, "id", None))
    entries = 0
    for item in todo:
        for type_id, delta in item.data["deltas"].items():
            ledger.adjust(db, item.data["employee_id"], int(type_id), year, Decimal(delta["days"]),
                          f"Opening balance from Excel (set to {fmt_amount(Decimal(delta['target']))})",
                          created_by=getattr(user, "id", None))
            entries += 1
    return {"saved": len(todo), "entries": entries}
