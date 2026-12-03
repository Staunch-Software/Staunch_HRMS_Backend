"""EPFO ECR 2.0 text file for a wage month: one line per member, eleven
fields joined by "#~#", no header.

    UAN #~# member name #~# gross wages #~# EPF wages #~# EPS wages #~# EDLI wages
    #~# EPF contribution (employee) #~# EPS contribution #~# EPF-EPS difference
    #~# NCP days #~# refund of advances

Members: employees with employee PF deducted in the month's runs (see
common.runs_for_month). Amounts are whole rupees, rounded half up.

    EPF wages     the run's PF wages; capped at the PF wage ceiling when the
                  deducted PF shows the contribution was on capped wages
    EPS wages     EPF wages capped at the EPS ceiling; 0 once the member had
                  turned 58 before the wage month started
    EDLI wages    EPF wages capped at the PF wage ceiling
    EPS           EPS wages x employer EPS rate (8.33%)
    EPF-EPS diff  employer share (EPF wages x (EPS + EPF employer rates)) - EPS
    NCP days      LOP days of the month
Rates and ceilings come from the active PF config, else the statutory
defaults (12% / 8.33% / 3.67%, Rs 15,000)."""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.services.payroll_engine.statutory.pf import get_active_pf_config
from app.services.reports.common import (
    UAN_RE, ZERO, EmployeePay, Filters, collect_pay, dec, full_name, parse_month, rupees, runs_for_month,
    statutory_codes,
)

SEPARATOR = "#~#"
EPS_AGE_LIMIT = 58
DEFAULT_RATES = {
    "employee_rate": Decimal("0.12"), "employer_eps_rate": Decimal("0.0833"),
    "employer_epf_rate": Decimal("0.0367"), "wage_ceiling": Decimal("15000"), "eps_wage_ceiling": Decimal("15000"),
}


@dataclass
class PFRates:
    employee_rate: Decimal
    employer_eps_rate: Decimal
    employer_epf_rate: Decimal
    wage_ceiling: Decimal
    eps_wage_ceiling: Decimal
    from_config: bool


def pf_rates(db: Session, as_of: date) -> PFRates:
    config = get_active_pf_config(db, as_of)
    if config is None:
        return PFRates(**DEFAULT_RATES, from_config=False)
    return PFRates(**{key: dec(getattr(config, key)) for key in DEFAULT_RATES}, from_config=True)


def age_on(date_of_birth: Optional[date], day: date) -> Optional[int]:
    if date_of_birth is None:
        return None
    return day.year - date_of_birth.year - ((day.month, day.day) < (date_of_birth.month, date_of_birth.day))


@dataclass
class ECRMember:
    employee_id: int
    employee_code: str
    uan: str
    name: str
    gross_wages: int
    epf_wages: int
    eps_wages: int
    edli_wages: int
    epf_contribution: int
    eps_contribution: int
    epf_eps_difference: int
    ncp_days: int
    refund_of_advances: int = 0

    def line(self) -> str:
        return SEPARATOR.join(str(v) for v in (
            self.uan, self.name, self.gross_wages, self.epf_wages, self.eps_wages, self.edli_wages,
            self.epf_contribution, self.eps_contribution, self.epf_eps_difference, self.ncp_days,
            self.refund_of_advances,
        ))


def epf_wages_for(pay_wages: Optional[Decimal], employee_pf: Decimal, rates: PFRates) -> tuple[Decimal, bool]:
    """(EPF wages, consistent): the wages the deducted employee PF was worked
    out on - the run's PF wages, those capped at the ceiling, or (for a PF
    capped at an employee-specific amount) PF / employee rate. Without PF
    wages on the run line they are derived from the PF."""
    derived = (employee_pf / rates.employee_rate).quantize(Decimal("1")) if rates.employee_rate else ZERO
    if pay_wages is None or pay_wages <= 0:
        return derived, False
    for candidate in (pay_wages, min(pay_wages, rates.wage_ceiling)):
        if abs(rupees(candidate * rates.employee_rate) - rupees(employee_pf)) <= 1:
            return candidate, True
    if derived <= pay_wages:
        return derived, True
    return pay_wages, False


def build_member(pay: EmployeePay, employee_pf: Decimal, rates: PFRates, first: date) -> tuple[ECRMember, list[str]]:
    employee = pay.employee
    notes = []
    epf_wages, consistent = epf_wages_for(pay.pf_wages, employee_pf, rates)
    if not consistent:
        notes.append(f"Employee PF {rupees(employee_pf)} is not {(rates.employee_rate * 100).normalize():f}% of EPF wages "
                     f"{rupees(epf_wages)}; check the PF wages on the run.")
    age = age_on(employee.date_of_birth, first)
    over_age = age is not None and age >= EPS_AGE_LIMIT
    eps_wages = ZERO if over_age else min(epf_wages, rates.eps_wage_ceiling)
    edli_wages = min(epf_wages, rates.wage_ceiling)
    eps = rupees(eps_wages * rates.employer_eps_rate)
    employer_share = rupees(epf_wages * (rates.employer_eps_rate + rates.employer_epf_rate))
    member = ECRMember(
        employee_id=employee.id,
        employee_code=employee.employee_code,
        uan=(employee.uan_number or "").strip(),
        name=full_name(employee).upper(),
        gross_wages=rupees(pay.gross),
        epf_wages=rupees(epf_wages),
        eps_wages=rupees(eps_wages),
        edli_wages=rupees(edli_wages),
        epf_contribution=rupees(employee_pf),
        eps_contribution=eps,
        epf_eps_difference=max(0, employer_share - eps),
        ncp_days=rupees(pay.lop_days),
    )
    if over_age:
        notes.append(f"Aged {age}: EPS wages and EPS contribution are 0.")
    if employee.date_of_birth is None:
        notes.append("Date of birth missing: EPS applied without the age-58 check.")
    return member, notes


@dataclass
class ECRResult:
    month: str
    members: list[ECRMember] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rates: Optional[PFRates] = None

    @property
    def text(self) -> str:
        return "\n".join(m.line() for m in self.members) + ("\n" if self.members else "")

    def totals(self) -> dict:
        keys = ("gross_wages", "epf_wages", "eps_wages", "edli_wages", "epf_contribution", "eps_contribution",
                "epf_eps_difference", "ncp_days")
        return {k: sum(getattr(m, k) for m in self.members) for k in keys}


def problem(pay_or_member, severity: str, code: str, message: str) -> dict:
    return {"employee_id": pay_or_member.employee_id, "employee_code": pay_or_member.employee_code,
            "name": pay_or_member.name, "severity": severity, "code": code, "message": message}


def build_ecr(db: Session, month: str, filters: Optional[Filters] = None) -> ECRResult:
    first, last = parse_month(month)
    filters = filters or Filters()
    selection = runs_for_month(db, first, last, filters.pay_group_id)
    codes = statutory_codes(db)
    rates = pf_rates(db, last)
    result = ECRResult(month=month, warnings=list(selection.warnings), rates=rates)
    if not rates.from_config:
        result.warnings.append("No active PF config: statutory default rates (12%, 8.33%, 3.67%) and the "
                               "Rs 15,000 ceiling were used.")
    if not selection.runs:
        result.warnings.append("No calculated or approved payroll run ends in this month.")

    for pay in collect_pay(db, selection.runs, filters):
        employee_pf = pay.amount(codes.pf_ee, "Deduction")
        if employee_pf <= 0:
            continue
        member, notes = build_member(pay, employee_pf, rates, first)
        result.members.append(member)
        if not member.uan:
            result.problems.append(problem(member, "error", "uan_missing", "UAN is missing."))
        elif not UAN_RE.match(member.uan):
            result.problems.append(problem(member, "error", "uan_invalid", "UAN must be 12 digits."))
        if not member.name:
            result.problems.append(problem(member, "error", "name_missing", "Member name is missing."))
        if member.epf_wages <= 0:
            result.problems.append(problem(member, "error", "epf_wages_zero", "EPF wages are 0."))
        for note in notes:
            result.problems.append(problem(member, "warning", "check", note))
    seen: dict[str, str] = {}
    for member in result.members:
        if member.uan and member.uan in seen:
            result.problems.append(problem(member, "error", "uan_duplicate",
                                           f"Same UAN as {seen[member.uan]}."))
        seen.setdefault(member.uan, member.employee_code)
    return result
