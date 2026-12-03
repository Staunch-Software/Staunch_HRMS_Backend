"""Blank employee master template: an empty "Employee Master" sheet with
every column the import reads, and an Instructions sheet with one line per
column (required or not, format, example). The data sheet has no example
row, so a template uploaded as-is changes nothing."""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from app.services.employee_import.workbook import FIELD_LABELS, MASTER_LAYOUT

EXTRA_LABELS = {
    "reporting_manager_code": "Reporting Manager ID", "date_of_leaving": "Date of Leaving",
    "work_email": "Work Email", "attendance_exempt": "Attendance Exempt", "payroll_exempt": "Payroll Exempt",
    "approval_exempt": "Approval Exempt",
}
REQUIRED = {"employee_code", "name"}

# field -> (what to enter, example)
GUIDE = {
    "employee_code": ("Unique ID. Existing IDs are updated, new IDs are created", "STEMP0999"),
    "name": ("Full name; the last word becomes the last name", "Arun Kumar"),
    "gender": ("Male / Female / Other", "Male"),
    "date_of_birth": ("DD-MM-YYYY or an Excel date", "15-06-1995"),
    "mobile_number": ("10 digits", "9876543210"),
    "personal_email": ("Email address", "arun@example.com"),
    "department": ("Created if it does not exist", "Software"),
    "designation": ("Created if it does not exist", "Software Engineer"),
    "employment_type": ("Permanent / Contract / Apprentice / Internship", "Permanent"),
    "date_of_joining": ("DD-MM-YYYY or an Excel date", "01-04-2024"),
    "work_location": ("Created if it does not exist", "Chennai"),
    "status": ("Active, or Resigned / Relieved / Inactive", "Active"),
    "pf_applicable": ("Yes / No", "Yes"),
    "uan_number": ("12 digits", "101234567890"),
    "esi_applicable": ("Yes / No", "No"),
    "esi_number": ("ESI insurance number", "3100123456"),
    "bank_name": ("Bank name", "ICICI Bank"),
    "account_number": ("Digits only; type it as text so Excel keeps leading zeros", "001234567890"),
    "ifsc_code": ("11 characters", "ICIC0000001"),
    "certifications": ("Free text", ""),
    "highest_qualification": ("Free text", "B.E"),
    "year_of_passing": ("4-digit year", "2016"),
    "university": ("Free text", "Anna University"),
    "apprenticeship_type": ("Apprentices only", ""),
    "enrollment_id": ("Apprentices only", ""),
    "contract_no": ("Contract staff only", ""),
    "contract_start_date": ("DD-MM-YYYY", ""),
    "contract_end_date": ("DD-MM-YYYY", ""),
    "stipend_amount": ("Number, interns / apprentices only", ""),
    "remarks": ("Free text", ""),
    "permanent_address": ("Free text", ""),
    "aadhaar_number": ("12 digits, typed as text", "123412341234"),
    "pan_number": ("5 letters, 4 digits, 1 letter", "ABCDE1234F"),
    "father_spouse_name": ("Name", "Kumar R"),
    "relation": ("Father / Mother / Spouse ...", "Father"),
    "emergency_contact_number": ("10 digits", "9876500000"),
    "blood_group": ("A+, B-, O+, AB+ ...", "O+"),
    "insurance_applicable": ("Yes / No", "Yes"),
    "geographic_location": ("Free text", ""),
    "client": ("Site client, if any", ""),
    "client_branch": ("Site client branch, if any", ""),
    "reporting_manager_code": ("Employee ID of the person's manager", "STEMP0266"),
    "date_of_leaving": ("DD-MM-YYYY, for people who have left", ""),
    "work_email": ("Office email; used for notifications", "arun@staunchtec.com"),
    "attendance_exempt": ("Yes = left out of attendance processing", "No"),
    "payroll_exempt": ("Yes = left out of payroll runs and statutory files", "No"),
    "approval_exempt": ("Yes = own leave and requests are approved automatically", "No"),
}

INSTRUCTIONS = [
    "Keep the data sheet named 'Employee Master'. Other accepted sheet names: 'NATS Employee Master', 'NATS',",
    "'Staff & Internship Staffs' and 'Relieved Employees' (everyone on that sheet is imported as Inactive).",
    "Row 1 holds the column headings and data starts on row 2. Column order does not matter: headings are matched by name.",
    "Required: Employee ID and Employee Name (highlighted). A blank cell keeps the value already saved.",
    "Nothing is saved until you confirm the preview screen.",
]


def columns() -> list[tuple[str, str]]:
    labels = {"employee_code": "Employee ID", **FIELD_LABELS, **EXTRA_LABELS}
    fields = [f for f in MASTER_LAYOUT if f] + list(EXTRA_LABELS)
    return [(f, labels[f]) for f in fields]


def build_master_template() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Employee Master"
    cols = columns()
    ws.append([label for _, label in cols])
    required_fill = PatternFill("solid", fgColor="FFF2CC")
    for index, (field, label) in enumerate(cols, start=1):
        cell = ws.cell(row=1, column=index)
        cell.font = Font(bold=True)
        if field in REQUIRED:
            cell.fill = required_fill
        ws.column_dimensions[cell.column_letter].width = max(14, len(label) + 4)
        ws.column_dimensions[cell.column_letter].number_format = "@"
    ws.freeze_panes = "C2"

    notes = wb.create_sheet("Instructions")
    for line in INSTRUCTIONS:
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
    return buffer.getvalue()
