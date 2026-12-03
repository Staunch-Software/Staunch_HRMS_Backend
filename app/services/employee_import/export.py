"""Employee master export: every employee in the import template's columns,
so the file can be uploaded on another server (go-live) or edited and
uploaded back. Holds full PAN, Aadhaar and bank account numbers: the API
records an activity entry for each download."""
from datetime import date
from io import BytesIO
from typing import Any, Optional

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from sqlalchemy.orm import Session, selectinload

from app.models.employee import Employee, EmployeeBankAccount
from app.services.employee_import.template import GUIDE, INSTRUCTIONS, REQUIRED, columns

TEXT_FIELDS = {"employee_code", "mobile_number", "uan_number", "esi_number", "account_number", "aadhaar_number",
               "emergency_contact_number", "year_of_passing", "enrollment_id", "contract_no", "ifsc_code"}
BOOL_FIELDS = {"pf_applicable", "esi_applicable", "insurance_applicable", "attendance_exempt", "payroll_exempt",
               "approval_exempt"}


def _bank(employee: Employee) -> Optional[EmployeeBankAccount]:
    accounts = [a for a in employee.bank_accounts if a.is_active]
    return max(accounts, key=lambda a: a.id) if accounts else None


def _value(employee: Employee, field: str, bank: Optional[EmployeeBankAccount]) -> Any:
    if field == "name":
        return " ".join(p for p in (employee.first_name, employee.middle_name, employee.last_name) if p)
    if field == "department":
        return employee.department.name if employee.department else None
    if field == "designation":
        return employee.designation.name if employee.designation else None
    if field == "work_location":
        return employee.work_location.name if employee.work_location else None
    if field == "reporting_manager_code":
        return employee.reporting_manager.employee_code if employee.reporting_manager else None
    if field in ("bank_name", "account_number", "ifsc_code"):
        return getattr(bank, field) if bank else None
    value = getattr(employee, field, None)
    if field in BOOL_FIELDS:
        return None if value is None else ("Yes" if value else "No")
    if value is not None and field in TEXT_FIELDS:
        return str(value)
    if hasattr(value, "is_finite"):  # Decimal
        return float(value)
    return value


def build_master_export(db: Session) -> tuple[bytes, int]:
    employees = (
        db.query(Employee)
        .options(selectinload(Employee.bank_accounts), selectinload(Employee.department),
                 selectinload(Employee.designation), selectinload(Employee.work_location),
                 selectinload(Employee.reporting_manager))
        .order_by(Employee.status, Employee.employee_code)
        .all()
    )
    cols = columns()
    wb = Workbook()
    ws = wb.active
    ws.title = "Employee Master"
    ws.append([label for _, label in cols])
    required_fill = PatternFill("solid", fgColor="FFF2CC")
    for index, (field, label) in enumerate(cols, start=1):
        cell = ws.cell(row=1, column=index)
        cell.font = Font(bold=True)
        if field in REQUIRED:
            cell.fill = required_fill
        ws.column_dimensions[cell.column_letter].width = max(14, len(label) + 4)
    for employee in employees:
        bank = _bank(employee)
        ws.append([_value(employee, field, bank) for field, _ in cols])
    for index, (field, _) in enumerate(cols, start=1):
        for (cell,) in ws.iter_rows(min_row=2, min_col=index, max_col=index):
            if field in TEXT_FIELDS:
                cell.number_format = "@"
            elif isinstance(cell.value, date):
                cell.number_format = "DD-MM-YYYY"
    ws.freeze_panes = "C2"

    notes = wb.create_sheet("Instructions")
    for line in INSTRUCTIONS + ["This export holds full PAN, Aadhaar and bank account numbers. Keep it private "
                                "and delete it once imported."]:
        notes.append([line])
    notes.append([])
    notes.append(["Column", "Required", "What to enter", "Example"])
    header_row = notes.max_row
    for field, label in cols:
        what, example = GUIDE.get(field, ("", ""))
        notes.append([label, "Yes" if field in REQUIRED else "No", what, example])
    for cell in notes[header_row]:
        cell.font = Font(bold=True)
    for col, width in zip("ABCD", (28, 10, 60, 24)):
        notes.column_dimensions[col].width = width

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue(), len(employees)
