"""Shared pieces of the HR reports and statutory files: month parsing, which
payroll runs count for a month, statutory component codes, per-employee
aggregation of run lines and the Excel table writer."""
import calendar
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable, Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session, joinedload

from app.models.employee import Employee
from app.models.pay_group import PayGroup
from app.models.payroll_run import PayrollRun, PayrollRunLineItem
from app.models.salary_component import SalaryComponent

ZERO = Decimal("0")
FINAL_STATUSES = ("Approved", "Paid")
PROVISIONAL_STATUSES = ("Calculated", "PendingApproval")
UAN_RE = re.compile(r"^\d{12}$")
IP_RE = re.compile(r"^\d{10}$")
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
ACCOUNT_RE = re.compile(r"^\d{9,18}$")


class ReportError(ValueError):
    """Bad report parameters; the API turns it into a 422."""


def dec(value) -> Decimal:
    if value is None or value == "":
        return ZERO
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return ZERO


def rupees(value) -> int:
    return int(dec(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def money(value) -> float:
    return float(dec(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def full_name(employee: Optional[Employee]) -> str:
    if employee is None:
        return ""
    parts = (employee.first_name, employee.middle_name, employee.last_name)
    return re.sub(r"\s+", " ", " ".join(p.strip() for p in parts if p and p.strip()))


def parse_month(value: str) -> tuple[date, date]:
    match = re.fullmatch(r"(\d{4})-(\d{2})", (value or "").strip())
    if not match or not 1 <= int(match.group(2)) <= 12:
        raise ReportError("month must be YYYY-MM")
    year, month = int(match.group(1)), int(match.group(2))
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def month_label(first: date) -> str:
    return first.strftime("%b %Y")


def previous_month(first: date) -> date:
    return date(first.year - 1, 12, 1) if first.month == 1 else date(first.year, first.month - 1, 1)


@dataclass
class Filters:
    pay_group_id: Optional[int] = None
    department_id: Optional[int] = None
    work_location_id: Optional[int] = None

    def employee_ok(self, employee: Optional[Employee]) -> bool:
        if employee is None:
            return False
        if self.department_id is not None and employee.department_id != self.department_id:
            return False
        if self.work_location_id is not None and employee.work_location_id != self.work_location_id:
            return False
        return True


# --- which runs count for a month ---------------------------------------------

@dataclass
class RunSelection:
    runs: list[PayrollRun]
    warnings: list[str]


def run_label(run: PayrollRun) -> str:
    group = run.pay_group.name if run.pay_group is not None else "Component engine"
    return f"Run #{run.id} ({group})"


def runs_for_month(db: Session, first: date, last: date, pay_group_id: Optional[int] = None) -> RunSelection:
    """Runs whose period ends in the month. Per pay group (and run type) the
    Approved/Paid runs count; when none is approved the latest Calculated or
    Pending approval run counts instead, with a warning."""
    query = db.query(PayrollRun).options(joinedload(PayrollRun.pay_group)).filter(
        PayrollRun.period_end >= first, PayrollRun.period_end <= last,
        PayrollRun.status.in_(FINAL_STATUSES + PROVISIONAL_STATUSES),
    )
    if pay_group_id is not None:
        query = query.filter(PayrollRun.pay_group_id == pay_group_id)
    groups: dict[tuple, list[PayrollRun]] = defaultdict(list)
    for run in query.order_by(PayrollRun.id):
        groups[(run.pay_group_id, run.run_type)].append(run)

    chosen, warnings = [], []
    for runs in groups.values():
        final = [r for r in runs if r.status in FINAL_STATUSES]
        if final:
            chosen.extend(final)
            for skipped in (r for r in runs if r.status not in FINAL_STATUSES):
                warnings.append(f"{run_label(skipped)} is {skipped.status} and was left out: the month already "
                                "has an approved run for this pay group.")
            continue
        latest = runs[-1]
        chosen.append(latest)
        warnings.append(f"{run_label(latest)} is {latest.status}, not yet approved: figures may still change.")
        for skipped in runs[:-1]:
            warnings.append(f"{run_label(skipped)} was left out: a newer run (#{latest.id}) exists for this pay "
                            "group and month.")
    chosen.sort(key=lambda r: r.id)
    return RunSelection(chosen, warnings)


# --- statutory component codes ------------------------------------------------

@dataclass
class StatutoryCodes:
    pf_ee: set[str] = field(default_factory=lambda: {"PF_EE"})
    pf_er: set[str] = field(default_factory=lambda: {"PF_ER"})
    esi_ee: set[str] = field(default_factory=lambda: {"ESI_EE"})
    esi_er: set[str] = field(default_factory=lambda: {"ESI_ER"})
    tds: set[str] = field(default_factory=lambda: {"TDS"})
    pt: set[str] = field(default_factory=lambda: {"PT"})


_TAG_ATTR = {"PF_EE": "pf_ee", "PF_ER": "pf_er", "ESI_EE": "esi_ee", "ESI_ER": "esi_er", "PT": "pt"}
_STATUTORY_TYPE_ATTR = {"PF": "pf_ee", "ESI": "esi_ee", "TDS": "tds", "PT": "pt"}


def statutory_codes(db: Session) -> StatutoryCodes:
    """Standard pay-group codes, plus any pay-group line carrying a statutory
    tag and any salary component with a statutory type."""
    codes = StatutoryCodes()
    for (definition,) in db.query(PayGroup.definition):
        for line in (definition or {}).get("lines") or []:
            attr = _TAG_ATTR.get((line.get("statutory_tag") or "").upper())
            if attr and line.get("code"):
                getattr(codes, attr).add(str(line["code"]).upper())
    for code, stype, ctype in db.query(SalaryComponent.code, SalaryComponent.statutory_type,
                                       SalaryComponent.component_type):
        attr = _STATUTORY_TYPE_ATTR.get((stype or "").upper())
        if attr and (ctype or "").lower() == "deduction":
            getattr(codes, attr).add(code.upper())
    return codes


def breakdown_sum(entries: Iterable[dict], codes: set[str], component_type: str) -> Decimal:
    total = ZERO
    for entry in entries or []:
        if entry.get("component_type") == component_type and (entry.get("component_code") or "").upper() in codes:
            total += dec(entry.get("resolved_amount"))
    return total


# --- per-employee aggregation ---------------------------------------------------

AMOUNT_TYPES = ("Earning", "Reimbursement", "Deduction", "EmployerCost")


@dataclass
class EmployeePay:
    employee: Employee
    runs: list[PayrollRun] = field(default_factory=list)
    lines: list[PayrollRunLineItem] = field(default_factory=list)
    gross: Decimal = ZERO
    deductions: Decimal = ZERO
    reimbursements: Decimal = ZERO
    net: Decimal = ZERO
    paid_days: Decimal = ZERO
    lop_days: Decimal = ZERO
    pf_wages: Optional[Decimal] = None
    esi_wages: Optional[Decimal] = None
    components: dict[tuple[str, str], Decimal] = field(default_factory=lambda: defaultdict(lambda: ZERO))

    def add(self, run: PayrollRun, line: PayrollRunLineItem) -> None:
        self.runs.append(run)
        self.lines.append(line)
        self.gross += dec(line.gross_earnings)
        self.deductions += dec(line.total_deductions)
        self.reimbursements += dec(line.total_reimbursements)
        self.net += dec(line.net_pay)
        self.paid_days += dec(line.paid_days)
        self.lop_days += dec(line.lop_days)
        if line.pf_wages is not None:
            self.pf_wages = (self.pf_wages or ZERO) + dec(line.pf_wages)
        if line.esi_wages is not None:
            self.esi_wages = (self.esi_wages or ZERO) + dec(line.esi_wages)
        for entry in line.computation_breakdown or []:
            ctype, code = entry.get("component_type"), (entry.get("component_code") or "").upper()
            if ctype in AMOUNT_TYPES and code and not code.startswith("_"):
                self.components[(ctype, code)] += dec(entry.get("resolved_amount"))

    def amount(self, codes: set[str], component_type: str) -> Decimal:
        return sum((v for (t, c), v in self.components.items() if t == component_type and c in codes), ZERO)

    @property
    def employer_cost(self) -> Decimal:
        return sum((v for (t, _), v in self.components.items() if t == "EmployerCost"), ZERO)

    @property
    def pay_group_names(self) -> str:
        names = []
        for run in self.runs:
            name = run.pay_group.name if run.pay_group is not None else "Component engine"
            if name not in names:
                names.append(name)
        return ", ".join(names)

    @property
    def latest_pay_date(self) -> Optional[date]:
        return max((r.pay_date for r in self.runs), default=None)


def collect_pay(db: Session, runs: list[PayrollRun], filters: Optional[Filters] = None) -> list[EmployeePay]:
    """Included lines of `runs`, one EmployeePay per employee, by employee code."""
    filters = filters or Filters()
    if not runs:
        return []
    by_id = {r.id: r for r in runs}
    lines = (
        db.query(PayrollRunLineItem)
        .options(joinedload(PayrollRunLineItem.employee).joinedload(Employee.department))
        .filter(PayrollRunLineItem.payroll_run_id.in_(list(by_id)), PayrollRunLineItem.status == "Included")
        .order_by(PayrollRunLineItem.id)
        .all()
    )
    result: dict[int, EmployeePay] = {}
    for line in lines:
        if not filters.employee_ok(line.employee):
            continue
        pay = result.get(line.employee_id)
        if pay is None:
            pay = result[line.employee_id] = EmployeePay(line.employee)
        pay.add(by_id[line.payroll_run_id], line)
    return sorted(result.values(), key=lambda p: p.employee.employee_code)


def component_names(pays: Iterable[EmployeePay]) -> dict[tuple[str, str], str]:
    names: dict[tuple[str, str], str] = {}
    for pay in pays:
        for line in pay.lines:
            for entry in line.computation_breakdown or []:
                key = (entry.get("component_type"), (entry.get("component_code") or "").upper())
                if key in pay.components and key not in names:
                    names[key] = entry.get("component_name") or key[1]
    return names


# --- Excel ----------------------------------------------------------------------

HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
HEADER_FONT = Font(bold=True, color="FFFFFF")
TOTAL_FILL = PatternFill("solid", fgColor="E8EEF5")
TOTAL_FONT = Font(bold=True)
TITLE_FONT = Font(bold=True, size=13)
NOTE_FONT = Font(italic=True, color="555555")
THIN = Side(style="thin", color="B7C3D0")
FORMATS = {"money": "#,##0.00", "number": "#,##0.00", "int": "0", "date": "DD-MM-YYYY", "text": "@"}
NUMERIC = ("money", "number", "int")


@dataclass
class Col:
    key: str
    header: str
    kind: str = "general"
    total: bool = False
    width: Optional[int] = None


def new_workbook() -> Workbook:
    wb = Workbook()
    wb.remove(wb.active)
    return wb


def write_table(wb: Workbook, title: str, columns: list[Col], rows: list[dict[str, Any]], *,
                heading: Optional[str] = None, notes: Iterable[str] = (), totals: bool = True,
                total_label: str = "Total", freeze_cols: int = 0):
    """A sheet with optional heading/notes lines, a styled header row (frozen,
    filterable), the rows and a bold totals row for columns with total=True."""
    ws = wb.create_sheet(title=title[:31])
    r = 1
    if heading:
        ws.cell(r, 1, heading).font = TITLE_FONT
        r += 1
    for note in notes:
        ws.cell(r, 1, note).font = NOTE_FONT
        r += 1
    if heading or notes:
        r += 1
    header_row = r
    for c, col in enumerate(columns, start=1):
        cell = ws.cell(header_row, c, col.header)
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        cell.border = Border(bottom=THIN)
    ws.row_dimensions[header_row].height = 30

    sums = defaultdict(lambda: ZERO)
    for i, row in enumerate(rows, start=header_row + 1):
        for c, col in enumerate(columns, start=1):
            value = row.get(col.key)
            if isinstance(value, Decimal):
                value = float(value)
            cell = ws.cell(i, c, value)
            if col.kind in FORMATS:
                cell.number_format = FORMATS[col.kind]
            if col.total and value not in (None, ""):
                sums[col.key] += dec(value)
    last = header_row + len(rows)
    if totals and any(col.total for col in columns):
        last += 1
        for c, col in enumerate(columns, start=1):
            value = None
            if c == 1:
                value = total_label
            elif col.total:
                total = sums[col.key]
                value = int(total) if col.kind == "int" else float(total)
            cell = ws.cell(last, c, value)
            cell.font, cell.fill = TOTAL_FONT, TOTAL_FILL
            cell.border = Border(top=THIN)
            if col.kind in NUMERIC:
                cell.number_format = FORMATS[col.kind]

    ws.freeze_panes = ws.cell(header_row + 1, freeze_cols + 1)
    if columns:
        ws.auto_filter.ref = f"A{header_row}:{get_column_letter(len(columns))}{max(header_row, header_row + len(rows))}"
    for c, col in enumerate(columns, start=1):
        if col.width:
            width = col.width
        else:
            longest = max([len(str(col.header))] + [len(_display(row.get(col.key))) for row in rows[:500]])
            width = min(max(longest + 2, 8), 48)
        ws.column_dimensions[get_column_letter(c)].width = width
    return ws


def _display(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (float, Decimal)):
        return f"{value:,.2f}"
    return str(value)


def workbook_bytes(wb: Workbook) -> bytes:
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
