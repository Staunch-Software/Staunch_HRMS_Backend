"""Pay profile import: one row per employee with the pay group, effective
date and the pay figures. Each changed row saves a new effective-dated
profile through app.services.pay_profiles (same rules as the employee
screen). The template lists every employee's current profile and the
active employees who have none yet."""
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.pay_group import EmployeePayProfile, PayGroup
from app.services.data_imports.common import (
    APPLY_ACTIONS, NEW, SKIPPED, UNCHANGED, UPDATE, Column, RowPlan, blank, employees_by_code, find_employee,
    fmt_amount, full_name, parse_amount, read_rows, parse_date, parse_yes_no_default, text, write_workbook, yes_no,
)
from app.services.pay_profiles import PayProfileError, check_profile, current_profile, save_profile

KIND = "pay-profiles"
TITLE = "Pay profiles"
COLUMNS = [
    Column("employee_code", "Employee ID", True, ("Emp ID", "Emp Code", "Employee Code"), 14),
    Column("name", "Employee Name", False, ("Name",), 28),
    Column("pay_group", "Pay Group", True, ("Pay Group Code", "Group"), 16),
    Column("effective_from", "Effective From", True, ("From", "Effective Date"), 15),
    Column("monthly_salary", "Monthly Salary", False, ("Salary", "Monthly Gross"), 15),
    Column("daily_wage", "Day Wage", False, ("Daily Wage", "Per Day Wage"), 12),
    Column("skill_level", "Skill Level", False, ("Skill",), 16),
    Column("pf_applicable", "PF Applicable", False, ("PF",), 14),
    Column("esi_applicable", "ESI Applicable", False, ("ESI",), 14),
    Column("pf_cap", "PF Cap", False, (), 10),
    Column("fixed_monthly_amount", "Fixed Monthly Amount", False, ("Fixed Amount",), 20),
]
GUIDE = [
    ("Employee ID", "Yes", "Must already exist (import the employee master first)", "STEMP0101"),
    ("Employee Name", "No", "For reference only, not read", "Arun Kumar"),
    ("Pay Group", "Yes", "Pay group code, e.g. CHENNAI_HO, TUTICORIN, KKNPP_HARI, MCBS, CCTV, ESFAS, BHAVNAGAR. "
                         "Leave blank to skip the row", "CHENNAI_HO"),
    ("Effective From", "Yes", "DD-MM-YYYY. Not before the employee's current profile date", "01-12-2026"),
    ("Monthly Salary", "No", "Monthly salary groups (e.g. CHENNAI_HO)", "30000"),
    ("Day Wage", "No", "Day-wage groups (site staff)", "700"),
    ("Skill Level", "No", "As the group's lookup tables expect, e.g. Skilled, Semi Skilled, Highly Skilled", "Skilled"),
    ("PF Applicable", "No", "Yes / No / Default (blank = follow the employee record, then the group)", "Yes"),
    ("ESI Applicable", "No", "Yes / No / Default", "Default"),
    ("PF Cap", "No", "Monthly cap on employee PF, rupees", "1800"),
    ("Fixed Monthly Amount", "No", "Paid instead of day wage x days (e.g. ESFAS engineers)", ""),
]
INSTRUCTIONS = [
    "Pay profiles: one row per employee. Keep this sheet first; row 1 holds the headings.",
    "A changed row saves a new profile from Effective From; the employee's previous profile ends the day before.",
    "A row identical to the employee's current profile is left alone, so the same file can be uploaded again.",
    "Rows with a blank Pay Group are skipped. Nothing is saved until you confirm the preview.",
]
NUMBER_FIELDS = ("monthly_salary", "daily_wage", "pf_cap", "fixed_monthly_amount")
LABELS = {c.field: c.heading for c in COLUMNS}


def _dec(value) -> Optional[Decimal]:
    return Decimal(str(value)).quantize(Decimal("0.01")) if value is not None else None


def read(db: Session, content: bytes) -> list[tuple[int, dict]]:
    return read_rows(content, COLUMNS)[0]


def build_template(db: Session) -> tuple[bytes, str]:
    rows = []
    listed = set()
    current = (
        db.query(EmployeePayProfile, Employee, PayGroup)
        .join(Employee, Employee.id == EmployeePayProfile.employee_id)
        .join(PayGroup, PayGroup.id == EmployeePayProfile.pay_group_id)
        .filter(EmployeePayProfile.effective_to.is_(None))
        .order_by(PayGroup.code, Employee.employee_code, EmployeePayProfile.effective_from.desc())
        .all()
    )
    for profile, employee, group in current:
        if employee.id in listed:
            continue
        listed.add(employee.id)
        rows.append([
            employee.employee_code, full_name(employee), group.code, profile.effective_from,
            _num(profile.monthly_salary), _num(profile.daily_wage), profile.skill_level,
            _yes_no_cell(profile.pf_applicable), _yes_no_cell(profile.esi_applicable), _num(profile.pf_cap),
            _num(profile.fixed_monthly_amount),
        ])
    missing = (
        db.query(Employee).filter(Employee.status == "Active", Employee.payroll_exempt.is_(False))
        .order_by(Employee.employee_code).all()
    )
    for employee in missing:
        if employee.id not in listed:
            rows.append([employee.employee_code, full_name(employee)] + [None] * (len(COLUMNS) - 2))
    content = write_workbook(TITLE, COLUMNS, rows, INSTRUCTIONS, GUIDE, number_formats={4: "DD-MM-YYYY"})
    return content, "pay_profiles.xlsx"


def _num(value):
    return float(value) if value is not None else None


def _kept_extra(profile: Optional[EmployeePayProfile], group: PayGroup) -> dict:
    """Custom employee fields are not in the sheet: keep the current ones when
    the group stays the same."""
    return dict(profile.extra or {}) if profile is not None and profile.pay_group_id == group.id else {}


def _yes_no_cell(value: Optional[bool]) -> str:
    return "" if value is None else ("Yes" if value else "No")


def _same(profile: EmployeePayProfile, group: PayGroup, values: dict) -> bool:
    if profile.pay_group_id != group.id:
        return False
    for name in NUMBER_FIELDS:
        if _dec(getattr(profile, name)) != values[name]:
            return False
    return ((profile.skill_level or None) == values["skill_level"]
            and profile.pf_applicable == values["pf_applicable"]
            and profile.esi_applicable == values["esi_applicable"])


def _describe(profile: Optional[EmployeePayProfile], group: PayGroup, effective_from: date, values: dict,
              groups_by_id: dict) -> list[str]:
    if profile is None:
        parts = [f"{group.code} from {effective_from:%d-%m-%Y}"]
        parts += [f"{LABELS[n]} {fmt_amount(values[n])}" for n in NUMBER_FIELDS if values[n] is not None]
        if values["skill_level"]:
            parts.append(f"skill {values['skill_level']}")
        return ["New profile: " + ", ".join(parts)]
    changes = [f"From {effective_from:%d-%m-%Y} (current profile from {profile.effective_from:%d-%m-%Y})"]
    if profile.pay_group_id != group.id:
        old = groups_by_id.get(profile.pay_group_id)
        changes.append(f"Pay group {old.code if old else '?'} -> {group.code}")
    for name in NUMBER_FIELDS:
        old = _dec(getattr(profile, name))
        if old != values[name]:
            changes.append(f"{LABELS[name]} {fmt_amount(old)} -> {fmt_amount(values[name])}")
    if (profile.skill_level or None) != values["skill_level"]:
        changes.append(f"Skill {profile.skill_level or 'blank'} -> {values['skill_level'] or 'blank'}")
    for name in ("pf_applicable", "esi_applicable"):
        if getattr(profile, name) != values[name]:
            changes.append(f"{LABELS[name]} {yes_no(getattr(profile, name))} -> {yes_no(values[name])}")
    return changes


def plan(db: Session, rows: list[tuple[int, dict]]) -> list[RowPlan]:
    employees = employees_by_code(db)
    groups = db.query(PayGroup).all()
    by_code = {g.code.upper(): g for g in groups}
    by_name = {g.name.strip().upper(): g for g in groups}
    groups_by_id = {g.id: g for g in groups}
    seen: set = set()
    plans = []
    for row_number, cells in rows:
        item = RowPlan(row_number, text(cells.get("employee_code")), text(cells.get("name")))
        plans.append(item)
        group_text = text(cells.get("pay_group"))
        if group_text is None and all(blank(cells.get(c.field)) for c in COLUMNS[3:]):
            item.action = SKIPPED
            item.warnings.append("No pay group given; row skipped.")
            continue
        employee = find_employee(item, employees, seen)
        group = by_code.get((group_text or "").upper()) or by_name.get((group_text or "").upper())
        if group_text is None:
            item.fail("Pay Group is required.")
        elif group is None:
            item.fail(f"Pay group '{group_text}' does not exist. Use one of: {', '.join(sorted(by_code))}.")
        effective_from = parse_date(cells.get("effective_from"), "Effective From", item)
        if blank(cells.get("effective_from")):
            item.fail("Effective From is required.")
        values = {name: parse_amount(cells.get(name), LABELS[name], item) for name in NUMBER_FIELDS}
        values["skill_level"] = text(cells.get("skill_level"))
        values["pf_applicable"] = parse_yes_no_default(cells.get("pf_applicable"), "PF Applicable", item)
        values["esi_applicable"] = parse_yes_no_default(cells.get("esi_applicable"), "ESI Applicable", item)
        if item.errors or employee is None or group is None:
            continue

        profile = current_profile(db, employee.id)
        if profile is not None and _same(profile, group, values):
            item.action = UNCHANGED
            item.changes.append(f"Same as the current profile ({group.code} from {profile.effective_from:%d-%m-%Y})")
            continue
        try:
            check_profile(db, employee.id, group, effective_from, {**values, "extra": _kept_extra(profile, group)})
        except PayProfileError as exc:
            item.fail(str(exc))
            continue
        item.action = UPDATE if profile is not None else NEW
        item.changes = _describe(profile, group, effective_from, values, groups_by_id)
        if employee.status != "Active":
            item.warnings.append(f"Employee is {employee.status}.")
        if employee.payroll_exempt:
            item.warnings.append("Employee is exempt from payroll, so this profile is not used in runs.")
        item.data = {"employee_id": employee.id, "group_id": group.id, "effective_from": effective_from,
                     "values": values}
    return plans


def apply(db: Session, plans: list[RowPlan], user) -> dict:
    saved = 0
    for item in plans:
        if item.action not in APPLY_ACTIONS:
            continue
        employee = db.get(Employee, item.data["employee_id"])
        group = db.get(PayGroup, item.data["group_id"])
        extra = _kept_extra(current_profile(db, employee.id), group)
        save_profile(db, employee, group, item.data["effective_from"], {**item.data["values"], "extra": extra},
                     user, note="Excel import")
        saved += 1
    return {"saved": saved}
