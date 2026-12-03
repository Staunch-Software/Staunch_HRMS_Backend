"""Form 24Q quarterly data (Excel) for keying into / importing to the return
preparation utility. Not the FVU file.

    Deductee details   per month and employee with TDS deducted: PAN (full),
                       section 192 (RPU code 92B), date of payment = run pay
                       date, amount paid = gross, TDS, regime
    Summary            per month: salary paid, TDS deducted, blank challan
                       columns to match against the challans
    Annexure II (Q4)   per employee for the financial year: gross, standard
                       deduction, old-regime deductions, taxable income, tax,
                       rebate, surcharge, cess, TDS deducted, regime"""
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.statutory import EmployeeTaxDeclaration
from app.services.payroll_engine.statutory.tds import DEFAULT_REGIME, REGIMES, compute_annual_tax, get_regime_rules
from app.services.reports.common import (
    PAN_RE, ZERO, Col, EmployeePay, Filters, ReportError, collect_pay, dec, full_name, money, month_label,
    new_workbook, runs_for_month, statutory_codes, workbook_bytes, write_table,
)

QUARTER_MONTHS = {1: (4, 5, 6), 2: (7, 8, 9), 3: (10, 11, 12), 4: (1, 2, 3)}
SECTION = "192"
RPU_SECTION_CODE = "92B"
PAN_NOT_AVAILABLE = "PANNOTAVBL"
PAN_INVALID = "PANINVALID"
DISCLAIMER = ("Data for the 24Q return preparation utility (RPU) - not the FVU file. Validate and generate the "
              "FVU in the NSDL/Protean RPU.")


def parse_fy(value: str) -> int:
    match = re.fullmatch(r"(\d{4})-(\d{2})", (value or "").strip())
    if not match or (int(match.group(1)) + 1) % 100 != int(match.group(2)):
        raise ReportError("financial_year must look like 2026-27")
    return int(match.group(1))


def quarter_months(fy_start_year: int, quarter: int) -> list[date]:
    if quarter not in QUARTER_MONTHS:
        raise ReportError("quarter must be 1, 2, 3 or 4")
    year = fy_start_year + 1 if quarter == 4 else fy_start_year
    return [date(year, m, 1) for m in QUARTER_MONTHS[quarter]]


def month_end(first: date) -> date:
    nxt = date(first.year + 1, 1, 1) if first.month == 12 else date(first.year, first.month + 1, 1)
    return date.fromordinal(nxt.toordinal() - 1)


def pan_for_return(pan: Optional[str]) -> tuple[str, Optional[str]]:
    """(value to report, problem code or None)."""
    text = (pan or "").strip().upper()
    if not text:
        return PAN_NOT_AVAILABLE, "pan_missing"
    if not PAN_RE.match(text):
        return PAN_INVALID, "pan_invalid"
    return text, None


@dataclass
class TDSResult:
    financial_year: str
    quarter: int
    deductees: list[dict] = field(default_factory=list)
    summary: list[dict] = field(default_factory=list)
    annexure: list[dict] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def totals(self) -> dict:
        return {"deductee_rows": len(self.deductees),
                "amount_paid": money(sum(dec(r["amount_paid"]) for r in self.deductees)),
                "tds": money(sum(dec(r["tds"]) for r in self.deductees))}


def _declarations(db: Session, fy: str) -> dict[int, EmployeeTaxDeclaration]:
    rows = db.query(EmployeeTaxDeclaration).filter(EmployeeTaxDeclaration.financial_year == fy)
    return {row.employee_id: row for row in rows}


def _regime(declaration: Optional[EmployeeTaxDeclaration]) -> str:
    if declaration is not None and declaration.regime_choice in REGIMES:
        return declaration.regime_choice
    return DEFAULT_REGIME


def _month_pay(db: Session, first: date, filters: Filters, warnings: list) -> list[EmployeePay]:
    selection = runs_for_month(db, first, month_end(first), filters.pay_group_id)
    warnings.extend(f"{month_label(first)}: {w}" for w in selection.warnings)
    return collect_pay(db, selection.runs, filters)


def build_24q(db: Session, financial_year: str, quarter: int, filters: Optional[Filters] = None) -> TDSResult:
    start_year = parse_fy(financial_year)
    months = quarter_months(start_year, quarter)
    filters = filters or Filters()
    codes = statutory_codes(db)
    declarations = _declarations(db, financial_year)
    result = TDSResult(financial_year=financial_year, quarter=quarter)
    flagged: set[int] = set()

    def check_pan(employee) -> str:
        value, issue = pan_for_return(employee.pan_number)
        if issue and employee.id not in flagged:
            flagged.add(employee.id)
            message = "PAN is missing (reported as PANNOTAVBL; TDS at 20% applies under section 206AA)." \
                if issue == "pan_missing" else "PAN format is invalid (reported as PANINVALID)."
            result.problems.append({"employee_id": employee.id, "employee_code": employee.employee_code,
                                    "name": full_name(employee), "severity": "error", "code": issue,
                                    "message": message})
        return value

    for first in months:
        pays = _month_pay(db, first, filters, result.warnings)
        month_rows = []
        for pay in pays:
            tds = pay.amount(codes.tds, "Deduction")
            if tds <= 0:
                continue
            employee = pay.employee
            paid_on = pay.latest_pay_date
            month_rows.append({
                "month": month_label(first), "employee_code": employee.employee_code, "pan": check_pan(employee),
                "name": full_name(employee), "section": SECTION, "section_code": RPU_SECTION_CODE,
                "payment_date": paid_on, "deduction_date": paid_on, "amount_paid": money(pay.gross),
                "tds": money(tds), "deposited": money(tds), "regime": _regime(declarations.get(employee.id)),
            })
        result.deductees.extend(month_rows)
        pay_dates = sorted({p.latest_pay_date for p in pays if p.latest_pay_date})
        result.summary.append({
            "month": month_label(first),
            "pay_dates": ", ".join(d.strftime("%d-%m-%Y") for d in pay_dates),
            "employees_paid": len(pays),
            "salary_paid": money(sum((p.gross for p in pays), ZERO)),
            "deductees": len(month_rows),
            "deductee_amount": money(sum(dec(r["amount_paid"]) for r in month_rows)),
            "tds": money(sum(dec(r["tds"]) for r in month_rows)),
        })
        if not pays:
            result.warnings.append(f"{month_label(first)}: no calculated or approved payroll run.")

    if quarter == 4:
        result.annexure = _annexure(db, start_year, financial_year, filters, codes, declarations, result, check_pan)
    return result


def _annexure(db, start_year, financial_year, filters, codes, declarations, result, check_pan) -> list[dict]:
    totals: dict[int, dict] = {}
    fy_first = date(start_year, 4, 1)
    for declaration in declarations.values():
        through = declaration.opening_through
        if through is None or not fy_first <= through or (declaration.opening_gross is None and declaration.opening_tds is None):
            continue
        employee = db.get(Employee, declaration.employee_id)
        if filters.pay_group_id is not None or not filters.employee_ok(employee):
            continue
        totals[employee.id] = {"employee": employee, "gross": dec(declaration.opening_gross),
                               "tds": dec(declaration.opening_tds), "through": through}
    for offset in range(12):
        year, month = (start_year, 4 + offset) if offset < 9 else (start_year + 1, offset - 8)
        first = date(year, month, 1)
        for pay in _month_pay(db, first, filters, []):
            row = totals.setdefault(pay.employee.id, {"employee": pay.employee, "gross": ZERO, "tds": ZERO})
            if row.get("through") and first <= row["through"]:
                continue  # covered by the opening salary/TDS paid before this system
            row["gross"] += pay.gross
            row["tds"] += pay.amount(codes.tds, "Deduction")

    fy_start, fy_end = date(start_year, 4, 1), date(start_year + 1, 3, 31)
    rules = {}
    rows = []
    for item in sorted(totals.values(), key=lambda r: r["employee"].employee_code):
        employee = item["employee"]
        declaration = declarations.get(employee.id)
        regime = _regime(declaration)
        if regime not in rules:
            rules[regime] = get_regime_rules(db, financial_year, regime)
            if rules[regime][0] is None or not rules[regime][1]:
                result.warnings.append(f"No {regime}-regime TDS config/slabs for FY {financial_year}: tax columns "
                                       "for those employees are blank.")
        config, slabs = rules[regime]
        previous_income = dec(declaration.previous_employer_income) if declaration else ZERO
        previous_tds = dec(declaration.previous_employer_tds) if declaration else ZERO
        old_deductions = dec(declaration.old_regime_deductions) if declaration and regime == "Old" else ZERO
        gross_total = item["gross"] + previous_income
        row = {
            "employee_code": employee.employee_code, "pan": check_pan(employee), "name": full_name(employee),
            "employment_from": max(fy_start, employee.date_of_joining or fy_start),
            "employment_to": min(fy_end, employee.date_of_leaving or fy_end),
            "regime": regime, "gross": money(item["gross"]), "previous_income": money(previous_income),
            "gross_total": money(gross_total), "old_deductions": money(old_deductions),
            "tds": money(item["tds"]), "previous_tds": money(previous_tds),
            "total_tds": money(item["tds"] + previous_tds),
        }
        if config is not None and slabs:
            standard = dec(config.standard_deduction)
            taxable = max(ZERO, gross_total - standard - old_deductions)
            tax = compute_annual_tax(taxable, config, slabs)
            row.update(
                standard_deduction=money(standard), taxable_income=money(taxable), tax=money(tax["tax"]),
                rebate=money(tax["rebate"] + tax["marginal_relief"]),
                surcharge=money(tax["surcharge"]), cess=money(tax["cess"]), tax_payable=money(tax["total"]),
                shortfall=money(tax["total"] - item["tds"] - previous_tds),
            )
        rows.append(row)
    return rows


def tds_workbook(result: TDSResult) -> bytes:
    wb = new_workbook()
    period = f"FY {result.financial_year} Q{result.quarter}"
    write_table(wb, "Deductee details", [
        Col("month", "Month"), Col("employee_code", "Employee code"), Col("pan", "PAN", "text"),
        Col("name", "Name"), Col("section", "Section"), Col("section_code", "Section code (RPU)"),
        Col("payment_date", "Date of payment/credit", "date"), Col("deduction_date", "Date of deduction", "date"),
        Col("amount_paid", "Amount paid/credited", "money", total=True),
        Col("tds", "Tax deducted (incl. surcharge and cess)", "money", total=True),
        Col("deposited", "Total tax deposited", "money", total=True), Col("regime", "Tax regime"),
    ], result.deductees, heading=f"24Q deductee details - {period}", notes=[DISCLAIMER], freeze_cols=2)
    write_table(wb, "Summary", [
        Col("month", "Month"), Col("pay_dates", "Pay date(s)"), Col("employees_paid", "Employees paid", "int", True),
        Col("salary_paid", "Salary paid (all employees)", "money", True),
        Col("deductees", "Deductees with TDS", "int", True),
        Col("deductee_amount", "Amount paid to deductees", "money", True),
        Col("tds", "TDS deducted", "money", True), Col("bsr", "Challan BSR code"),
        Col("deposit_date", "Date of deposit"), Col("challan_serial", "Challan serial no."),
        Col("challan_amount", "Challan amount"),
    ], result.summary, heading=f"24Q monthly summary - {period}",
        notes=[DISCLAIMER, "Fill the challan columns from the challans paid and check they match the TDS deducted."])
    if result.quarter == 4:
        write_table(wb, "Salary details (Annexure II)", [
            Col("employee_code", "Employee code"), Col("pan", "PAN", "text"), Col("name", "Name"),
            Col("employment_from", "Employed from", "date"), Col("employment_to", "Employed to", "date"),
            Col("regime", "Tax regime"), Col("gross", "Gross salary (this employer)", "money", True),
            Col("previous_income", "Salary from previous employer", "money", True),
            Col("gross_total", "Gross total salary", "money", True),
            Col("standard_deduction", "Standard deduction u/s 16(ia)", "money", True),
            Col("old_deductions", "Chapter VI-A and other deductions (old regime)", "money", True),
            Col("taxable_income", "Taxable income", "money", True), Col("tax", "Tax on total income", "money", True),
            Col("rebate", "Rebate u/s 87A (incl. marginal relief)", "money", True),
            Col("surcharge", "Surcharge", "money", True), Col("cess", "Health and education cess", "money", True),
            Col("tax_payable", "Tax payable", "money", True),
            Col("tds", "TDS deducted by this employer in the year", "money", True),
            Col("previous_tds", "TDS by previous employer", "money", True),
            Col("total_tds", "Total TDS", "money", True),
            Col("shortfall", "Shortfall (+) / excess (-)", "money", True),
        ], result.annexure, heading=f"24Q Annexure II salary details - FY {result.financial_year}",
            notes=[DISCLAIMER], freeze_cols=3)
    return workbook_bytes(wb)
