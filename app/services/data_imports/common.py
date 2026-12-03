"""Shared pieces of the go-live imports (pay profiles, opening salary/TDS,
opening leave balances): reading the first sheet by heading, the per-row
plan shown in the preview, value parsers and the .xlsx template writer.

Every import is upload -> preview (plan only, nothing written) -> commit
(plan again against the current data, apply the rows without errors)."""
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any, Iterable, Optional

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.services.employee_code import normalize_employee_code

MAX_FILE_BYTES = 10 * 1024 * 1024
HEADER_SCAN_ROWS = 5
REQUIRED_FILL = PatternFill("solid", fgColor="FFF2CC")
NEW, UPDATE, UNCHANGED, SKIPPED, ERROR = "new", "update", "unchanged", "skipped", "error"
APPLY_ACTIONS = (NEW, UPDATE)
MONTHS = {m.lower(): i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}
YES = {"yes", "y", "true", "1", "applicable"}
NO = {"no", "n", "false", "0", "not applicable", "na", "n/a"}
DEFAULT = {"", "default", "group default", "-"}


class ImportFileError(ValueError):
    """The file cannot be read at all (wrong type, missing columns)."""


@dataclass(frozen=True)
class Column:
    field: str
    heading: str
    required: bool = False
    aliases: tuple[str, ...] = ()
    width: int = 16

    def keys(self) -> set[str]:
        return {norm(self.heading), *(norm(a) for a in self.aliases)}


@dataclass
class RowPlan:
    row_number: int
    employee_code: Optional[str]
    name: Optional[str] = None
    action: str = UNCHANGED
    changes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)

    def fail(self, message: str) -> None:
        self.errors.append(message)
        self.action = ERROR

    def to_response(self) -> dict:
        return {"row_number": self.row_number, "employee_code": self.employee_code, "name": self.name,
                "action": self.action, "changes": self.changes, "errors": self.errors, "warnings": self.warnings}


def norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def text(value: Any) -> Optional[str]:
    if blank(value):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", str(value)).strip()


def read_rows(file_bytes: bytes, columns: list[Column], extra_matcher=None) -> tuple[list[tuple[int, dict]], dict]:
    """Rows of the first sheet as (excel row number, {field: value}). The
    heading row is the first of the first 5 rows holding every required
    column. `extra_matcher(heading) -> field or None` maps headings that are
    not fixed columns (e.g. one column per leave type). Returns the rows and
    {field: heading as written} for the matched columns."""
    if not file_bytes:
        raise ImportFileError("The uploaded file is empty.")
    if len(file_bytes) > MAX_FILE_BYTES:
        raise ImportFileError("The uploaded file is too large (max 10 MB).")
    try:
        workbook = load_workbook(BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - openpyxl raises many types for a bad file
        raise ImportFileError(f"Could not read the file as an .xlsx workbook: {exc}") from exc
    try:
        values = [tuple(r) for r in workbook.worksheets[0].iter_rows(values_only=True)]
    finally:
        workbook.close()

    required = [c for c in columns if c.required]
    for header_index, header in enumerate(values[:HEADER_SCAN_ROWS]):
        mapping: dict[int, str] = {}
        headings: dict[str, str] = {}
        for index, cell in enumerate(header):
            key = norm(cell)
            if not key:
                continue
            name = next((c.field for c in columns if key in c.keys()), None)
            if name is None and extra_matcher is not None:
                name = extra_matcher(str(cell))
            if name is not None and name not in headings:
                mapping[index] = name
                headings[name] = str(cell).strip()
        if all(c.field in headings for c in required):
            break
    else:
        names = ", ".join(c.heading for c in required)
        raise ImportFileError(f"The first sheet needs a heading row with: {names}. Start from the template.")

    rows = []
    for index in range(header_index + 1, len(values)):
        raw = values[index]
        if all(blank(v) for v in raw):
            continue
        rows.append((index + 1, {name: raw[col] if col < len(raw) else None for col, name in mapping.items()}))
    return rows, headings


def employees_by_code(db: Session) -> dict[str, Employee]:
    return {normalize_employee_code(e.employee_code): e for e in db.query(Employee).all()}


def find_employee(plan: RowPlan, employees: dict[str, Employee], seen: set) -> Optional[Employee]:
    if not plan.employee_code:
        plan.fail("Employee ID is required.")
        return None
    employee = employees.get(normalize_employee_code(plan.employee_code))
    if employee is None:
        plan.fail(f"Employee ID {plan.employee_code} was not found. Import the employee master first.")
        return None
    if employee.id in seen:
        plan.fail(f"Employee ID {plan.employee_code} is on more than one row; keep one.")
        return None
    seen.add(employee.id)
    plan.name = full_name(employee)
    return employee


def full_name(employee: Employee) -> str:
    return " ".join(p for p in (employee.first_name, employee.middle_name, employee.last_name) if p)


def parse_amount(value: Any, label: str, plan: RowPlan, allow_negative: bool = False) -> Optional[Decimal]:
    if blank(value):
        return None
    if isinstance(value, bool):
        plan.fail(f"{label}: '{value}' is not a number.")
        return None
    try:
        amount = Decimal(str(value).replace(",", "").replace("₹", "").replace("Rs.", "").strip())
    except InvalidOperation:
        plan.fail(f"{label}: '{value}' is not a number.")
        return None
    if not allow_negative and amount < 0:
        plan.fail(f"{label} cannot be negative.")
        return None
    return amount.quantize(Decimal("0.01"))


def parse_yes_no_default(value: Any, label: str, plan: RowPlan) -> Optional[bool]:
    """Yes -> True, No -> False, blank/Default -> None (follow the default)."""
    if isinstance(value, bool):
        return value
    token = (text(value) or "").lower()
    if token in DEFAULT:
        return None
    if token in YES:
        return True
    if token in NO:
        return False
    plan.fail(f"{label}: use Yes, No or Default, not '{value}'.")
    return None


def parse_date(value: Any, label: str, plan: RowPlan) -> Optional[date]:
    if blank(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = text(value)
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    plan.fail(f"{label}: '{value}' is not a date. Use DD-MM-YYYY.")
    return None


def parse_month(value: Any, label: str, plan: RowPlan) -> Optional[date]:
    """'2026-11', 'Nov-2026', 'Nov 2026', 'November 2026' or a date cell ->
    the first day of that month."""
    if blank(value):
        return None
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.replace(day=1)
    raw = text(value).lower()
    match = re.fullmatch(r"(\d{4})[-/.](\d{1,2})", raw)
    if match and 1 <= int(match.group(2)) <= 12:
        return date(int(match.group(1)), int(match.group(2)), 1)
    match = re.fullmatch(r"([a-z]+)[\s\-/']*(\d{2}|\d{4})", raw)
    if match:
        month = MONTHS.get(match.group(1)[:3])
        year = int(match.group(2))
        if month:
            return date(year + 2000 if year < 100 else year, month, 1)
    plan.fail(f"{label}: '{value}' is not a month. Use YYYY-MM, e.g. 2026-11.")
    return None


def fmt_amount(value: Optional[Decimal]) -> str:
    if value is None:
        return "blank"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def yes_no(value: Optional[bool]) -> str:
    return "Default" if value is None else ("Yes" if value else "No")


def summary(plans: Iterable[RowPlan]) -> dict:
    counts = {NEW: 0, UPDATE: 0, UNCHANGED: 0, SKIPPED: 0, ERROR: 0, "total": 0, "warnings": 0}
    for plan in plans:
        counts[plan.action] += 1
        counts["total"] += 1
        counts["warnings"] += bool(plan.warnings)
    return counts


def write_workbook(title: str, columns: list[Column], rows: list[list], instructions: list[str],
                   column_guide: list[tuple[str, str, str, str]], number_formats: Optional[dict] = None) -> bytes:
    """Data sheet first (headings bold, required ones highlighted), then an
    Instructions sheet with one line per column."""
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append([c.heading for c in columns])
    for index, column in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=index)
        cell.font = Font(bold=True)
        if column.required:
            cell.fill = REQUIRED_FILL
        ws.column_dimensions[cell.column_letter].width = column.width
    for row in rows:
        ws.append(row)
    for col_index, fmt in (number_formats or {}).items():
        for row_cells in ws.iter_rows(min_row=2, min_col=col_index, max_col=col_index):
            for cell in row_cells:
                cell.number_format = fmt
    ws.freeze_panes = "C2"

    notes = wb.create_sheet("Instructions")
    for line in instructions:
        notes.append([line])
    notes.append([])
    notes.append(["Column", "Required", "What to enter", "Example"])
    header_row = notes.max_row
    for guide in column_guide:
        notes.append(list(guide))
    for cell in notes[header_row]:
        cell.font = Font(bold=True)
    for col, width in zip("ABCD", (26, 10, 70, 18)):
        notes.column_dimensions[col].width = width

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
