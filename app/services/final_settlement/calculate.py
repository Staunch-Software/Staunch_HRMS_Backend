"""Full and final settlement: settings, the calculation and the approval
side effects.

Lines (each with the basis it was worked out from):
  FINAL_MONTH_PAY + FM_<code> deductions  pay from the 1st (or joining) to
      the last working day, less LOP, through the employee's pay group
      definition (formula tester); left out when a payroll run of that
      month already includes the employee
  LEAVE_ENC_<type>   balance of each encashable leave type on the LWD x day rate
  GRATUITY           15/26 x monthly basic+DA x years (a last part-year of
      6 months or more counts as a year), 5+ completed years, capped
  NOTICE_RECOVERY    (notice period - served) x monthly gross / 30, unless waived
  ADVANCE_RECOVERY   outstanding salary advances
  manual lines       HR-entered earnings/deductions
"""
import calendar
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.models.attendance_month import AttendanceMonthResult
from app.models.employee import Employee
from app.models.final_settlement import (
    BASIS_BASIC_DA_26,
    BASIS_GROSS_30,
    ENCASHMENT_BASES,
    SETTINGS_DEFAULTS,
    FinalSettlement,
    FinalSettlementSettings,
)
from app.models.leave import ENTRY_ADJUSTMENT, LeaveLedger, LeaveType
from app.models.pay_group import PayGroup
from app.models.payroll_run import PayrollRun, PayrollRunLineItem
from app.models.salary_advance import ADVANCE_ACTIVE, ADVANCE_CLOSED, RECOVERY_FINAL, AdvanceRecovery, SalaryAdvance
from app.models.user import AdminUser
from app.services import advances as adv
from app.services.payslip.words import indian_amount

ZERO = Decimal("0")
CENT = Decimal("0.01")
EARNING = "EARNING"
DEDUCTION = "DEDUCTION"
LEAVER_STATUS = "Inactive"
GRATUITY_MIN_YEARS = 5
REF_FINAL_SETTLEMENT = "final_settlement"
EXCLUDED_RUN_STATUSES = ("Cancelled", "Failed")


class SettlementError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def d(value) -> Decimal:
    if value is None or value == "":
        return ZERO
    return value if isinstance(value, Decimal) else Decimal(str(value))


def q2(value: Decimal) -> Decimal:
    return d(value).quantize(CENT, rounding=ROUND_HALF_UP)


def rs(value) -> str:
    return f"₹{indian_amount(value)}"


def num(value) -> str:
    value = d(value).normalize()
    return f"{value:f}" if value == value.to_integral() else f"{value:f}".rstrip("0")


def fmt_date(day: Optional[date]) -> str:
    return day.strftime("%d %b %Y") if day else ""


# --- settings -----------------------------------------------------------------

def get_settings(db: Session):
    row = db.query(FinalSettlementSettings).order_by(FinalSettlementSettings.id).first()
    if row is not None:
        return row
    return FinalSettlementSettings(**{k: (list(v) if isinstance(v, list) else v) for k, v in SETTINGS_DEFAULTS.items()})


def settings_dict(db: Session) -> dict:
    s = get_settings(db)
    return {
        "encashable_leave_codes": list(s.encashable_leave_codes or []),
        "encashment_basis": s.encashment_basis,
        "basic_da_codes": list(s.basic_da_codes or []),
        "default_notice_days": s.default_notice_days,
        "gratuity_cap": float(s.gratuity_cap) if s.gratuity_cap is not None else None,
        "leave_types": [{"code": t.code, "name": t.name} for t in db.query(LeaveType).order_by(LeaveType.code)],
    }


def update_settings(db: Session, values: dict, user_id: Optional[int]) -> FinalSettlementSettings:
    row = db.query(FinalSettlementSettings).order_by(FinalSettlementSettings.id).first()
    if row is None:
        row = get_settings(db)
        db.add(row)
    if "encashment_basis" in values and values["encashment_basis"] not in ENCASHMENT_BASES:
        raise SettlementError(f"encashment_basis must be one of {', '.join(ENCASHMENT_BASES)}")
    for key in ("encashable_leave_codes", "basic_da_codes"):
        if key in values and values[key] is not None:
            values[key] = sorted({str(c).strip().upper() for c in values[key] if str(c).strip()})
    if values.get("default_notice_days") is not None and values["default_notice_days"] < 0:
        raise SettlementError("default_notice_days cannot be negative")
    for key, value in values.items():
        if key in ("encashable_leave_codes", "basic_da_codes", "encashment_basis", "default_notice_days") \
                and value is None:
            continue
        setattr(row, key, value)
    row.updated_by = user_id
    db.flush()
    return row


# --- helpers ------------------------------------------------------------------

@dataclass
class Inputs:
    employee_id: int
    last_working_day: date
    resignation_date: Optional[date] = None
    notice_period_days: Optional[int] = None
    notice_recovery_waived: bool = False
    waiver_reason: Optional[str] = None
    lop_days: Optional[Decimal] = None
    monthly_basic_da_override: Optional[Decimal] = None
    monthly_gross_override: Optional[Decimal] = None
    remarks: Optional[str] = None


def employee_name(employee: Optional[Employee]) -> str:
    if employee is None:
        return ""
    return " ".join(p for p in (employee.first_name, employee.middle_name, employee.last_name) if p)


def service_parts(start: date, last: date) -> tuple[int, int, int]:
    """Completed (years, months, days) from `start` through `last`, inclusive."""
    end = last + timedelta(days=1)
    years, months, days = end.year - start.year, end.month - start.month, end.day - start.day
    if days < 0:
        months -= 1
        prev = end.replace(day=1) - timedelta(days=1)
        days += calendar.monthrange(prev.year, prev.month)[1]
    if months < 0:
        years -= 1
        months += 12
    return max(years, 0), max(months, 0), max(days, 0)


def service_label(years: int, months: int, days: int = 0) -> str:
    return f"{years}y {months}m" + (f" {days}d" if days else "")


def gratuity(basic_da: Decimal, years: int, months: int, cap: Optional[Decimal]) -> tuple[Decimal, str, int]:
    """(amount, basis, years counted). Not eligible below 5 completed years."""
    if years < GRATUITY_MIN_YEARS:
        return ZERO, f"Not eligible ({service_label(years, months)} of service; needs {GRATUITY_MIN_YEARS} years)", 0
    counted = years + (1 if months >= 6 else 0)
    amount = q2(Decimal(15) * d(basic_da) * counted / Decimal(26))
    basis = f"15/26 × {rs(basic_da)} × {counted} years"
    if months >= 6:
        basis += f" ({service_label(years, months)}: {months} months count as a year)"
    if cap is not None and amount > d(cap):
        basis += f"; {rs(amount)} capped at {rs(cap)}"
        amount = q2(d(cap))
    return amount, basis, counted


def notice_recovery(period: int, served: int, gross: Decimal, waived: bool, reason: Optional[str]) -> tuple[Decimal, str, int]:
    shortfall = max(period - served, 0)
    if shortfall == 0:
        return ZERO, f"Notice served in full ({served} of {period} days)", 0
    if waived:
        return ZERO, f"Waived{': ' + reason if reason else ''} (shortfall {shortfall} days)", shortfall
    amount = q2(Decimal(shortfall) * d(gross) / Decimal(30))
    return amount, f"{shortfall} days short ({served} of {period} served) × {rs(gross)} ÷ 30", shortfall


def _line(code, label, kind, amount, basis, manual=False, notes=None, line_id=None) -> dict:
    return {"id": line_id or code, "code": code, "label": label, "type": kind, "amount": float(q2(amount)),
            "basis": basis, "manual": manual, "notes": notes}


def _resolve_profile(db: Session, employee_id: int, on: date):
    from app.services.payroll_engine.pay_group_runner import resolve_pay_profile
    profile = resolve_pay_profile(db, employee_id, on)
    group = db.get(PayGroup, profile.pay_group_id) if profile is not None else None
    return profile, group


def _run_definition(db, group, employee, profile, raw_inputs: dict, month: str) -> dict:
    from app.services.payroll_engine.formula.tester import run_test
    from app.services.payroll_engine.pay_groups import group_config
    return run_test(db, group_config(group), employee, profile, None, raw_inputs, month, include_tds=False)


def _earnings(result: dict, codes: Optional[set] = None) -> Decimal:
    return sum(
        (d(li["resolved_amount"]) for li in result["line_items"]
         if li.get("component_type") == "Earning" and li.get("component_code") != "ROUND_OFF"
         and (codes is None or li.get("component_code") in codes)),
        ZERO,
    )


def payroll_run_covering(db: Session, employee_id: int, day: date) -> Optional[PayrollRun]:
    return (
        db.query(PayrollRun)
        .join(PayrollRunLineItem, PayrollRunLineItem.payroll_run_id == PayrollRun.id)
        .filter(PayrollRunLineItem.employee_id == employee_id, PayrollRunLineItem.status == "Included",
                PayrollRun.status.notin_(EXCLUDED_RUN_STATUSES),
                PayrollRun.period_start <= day, PayrollRun.period_end >= day)
        .order_by(PayrollRun.id.desc())
        .first()
    )


def open_advances(db: Session, employee_id: int) -> list[SalaryAdvance]:
    return (
        db.query(SalaryAdvance)
        .filter(SalaryAdvance.employee_id == employee_id, SalaryAdvance.status == ADVANCE_ACTIVE)
        .order_by(SalaryAdvance.given_on, SalaryAdvance.id)
        .all()
    )


# --- calculation --------------------------------------------------------------

def calculate(db: Session, employee: Employee, inp: Inputs, manual_lines: Optional[list] = None) -> dict:
    if employee.payroll_exempt:
        raise SettlementError(f"{employee.employee_code} is exempt from payroll; their settlement is handled "
                              "outside this system.")
    settings = get_settings(db)
    lwd = inp.last_working_day
    if employee.date_of_joining and lwd < employee.date_of_joining:
        raise SettlementError("The last working day is before the date of joining.")
    if inp.resignation_date and inp.resignation_date > lwd:
        raise SettlementError("The resignation date is after the last working day.")
    warnings: list[str] = []
    lines: list[dict] = []
    first = lwd.replace(day=1)
    month = f"{lwd.year:04d}-{lwd.month:02d}"
    dim = calendar.monthrange(lwd.year, lwd.month)[1]

    profile, group = _resolve_profile(db, employee.id, lwd)
    if group is None:
        warnings.append("No pay group profile is in force on the last working day: the final month's salary is "
                        "not calculated and monthly rates fall back to the employee's basic salary.")

    # Monthly rates from a full month of the pay group's definition.
    basic_da_codes = {str(c).upper() for c in (settings.basic_da_codes or [])}
    monthly_basic_da = monthly_gross = None
    if group is not None:
        full = _run_definition(db, group, employee, profile, {"HAS_INPUT": False}, month)
        if full["ok"]:
            monthly_gross = q2(_earnings(full))
            monthly_basic_da = q2(_earnings(full, basic_da_codes))
            if monthly_basic_da == 0:
                warnings.append(f"Pay group {group.code} has no basic + DA line ({', '.join(sorted(basic_da_codes))}); "
                                f"set the codes in settings or enter a monthly basic + DA override.")
        else:
            warnings.append(f"Pay group {group.code} could not be calculated: {full['error']['message']}")
    if monthly_basic_da is None:
        monthly_basic_da = q2(d(employee.basic_salary))
    if monthly_gross is None:
        monthly_gross = q2(d(employee.basic_salary))
    if inp.monthly_basic_da_override is not None:
        monthly_basic_da = q2(d(inp.monthly_basic_da_override))
    if inp.monthly_gross_override is not None:
        monthly_gross = q2(d(inp.monthly_gross_override))

    # (a) final month pay
    start = max(first, employee.date_of_joining) if employee.date_of_joining else first
    employed_days = (lwd - start).days + 1
    attendance = db.query(AttendanceMonthResult).filter(
        AttendanceMonthResult.employee_id == employee.id, AttendanceMonthResult.month == month).first()
    if attendance is not None:
        lop, lop_source = d(attendance.lop_days), "ATTENDANCE"
    else:
        lop, lop_source = d(inp.lop_days), "HR"
    if lop > employed_days:
        raise SettlementError(f"LOP ({num(lop)} days) is more than the {employed_days} days worked in the final month.")
    payable_days = Decimal(employed_days) - lop
    covering = payroll_run_covering(db, employee.id, lwd)
    final_month = {"from": start.isoformat(), "to": lwd.isoformat(), "days": employed_days, "lop_days": float(lop),
                   "payable_days": float(payable_days), "payroll_run_id": covering.id if covering else None}
    if covering is not None:
        warnings.append(f"Payroll run #{covering.id} ({covering.period_start:%b %Y}) already includes this employee; "
                        f"the final month's salary is not added again.")
    elif group is not None:
        from app.services.payroll_engine.formula.compiled import compile_definition
        from app.services.payroll_engine.pay_groups import group_config
        std = compile_definition(group_config(group)).standard_days
        absent = Decimal(dim - employed_days)
        tester_lop = q2(absent * std / Decimal(dim)) + lop
        raw = {"HAS_INPUT": True, "LOP_DAYS": tester_lop}
        if attendance is not None:
            raw["DAYS_PRESENT"] = d(attendance.present_days)
            raw["PAID_LEAVE_DAYS"] = d(attendance.paid_leave_days)
        else:
            raw["DAYS_PRESENT"] = max(std - tester_lop, ZERO)
        result = _run_definition(db, group, employee, profile, raw, month)
        if result["ok"]:
            gross = q2(_earnings(result))
            period = f"{start.day}–{lwd.day} {lwd:%b %Y}"
            basis = f"{employed_days} days ({period})"
            if lop:
                basis += f" less {num(lop)} LOP day{'s' if lop != 1 else ''} ({'attendance' if lop_source == 'ATTENDANCE' else 'entered by HR'})"
            basis += f" = {num(payable_days)} payable days, through pay group {group.code}"
            if employed_days < dim:
                basis += f" (LOP {num(tester_lop)} of {num(std)} standard days)"
            lines.append(_line("FINAL_MONTH_PAY", f"Salary for {period}", EARNING, gross, basis))
            for li in result["line_items"]:
                if li.get("component_type") == "Deduction" and d(li["resolved_amount"]) != 0:
                    lines.append(_line(f"FM_{li['component_code']}", f"{li['component_name']} (final month)",
                                       DEDUCTION, d(li["resolved_amount"]), li.get("formula_or_value")))
            warnings.extend(w for w in result["warnings"] if "No variable input" not in w)
        else:
            warnings.append(f"Final month salary could not be calculated: {result['error']['message']}")

    # (b) leave encashment
    basis_code = settings.encashment_basis or BASIS_BASIC_DA_26
    if basis_code == BASIS_GROSS_30:
        day_rate = q2(monthly_gross / Decimal(30))
        rate_basis = f"gross {rs(monthly_gross)} ÷ 30"
    else:
        day_rate = q2(monthly_basic_da / Decimal(26))
        rate_basis = f"basic + DA {rs(monthly_basic_da)} ÷ 26"
    from app.services.leave.balance import balance, leave_year_for
    codes = [str(c).upper() for c in (settings.encashable_leave_codes or [])]
    leave_year = leave_year_for(db, lwd)
    encashment = []
    for leave_type in db.query(LeaveType).filter(LeaveType.code.in_(codes)).order_by(LeaveType.code).all() if codes else []:
        days = balance(db, employee.id, leave_type.id, leave_year)
        encashment.append({"leave_type_id": leave_type.id, "code": leave_type.code, "days": float(days),
                           "leave_year": leave_year})
        if days <= 0:
            continue
        lines.append(_line(f"LEAVE_ENC_{leave_type.code}", f"Leave encashment ({leave_type.name})", EARNING,
                           q2(days * day_rate), f"{num(days)} days × {rs(day_rate)} ({rate_basis})"))

    # (c) gratuity
    if employee.date_of_joining:
        years, months, days = service_parts(employee.date_of_joining, lwd)
        amount, basis, counted = gratuity(monthly_basic_da, years, months, settings.gratuity_cap)
        lines.append(_line("GRATUITY", "Gratuity", EARNING, amount, basis))
    else:
        years = months = days = counted = 0
        warnings.append("The employee has no date of joining: service length and gratuity are not worked out.")

    # (d) notice pay recovery
    notice_period = inp.notice_period_days if inp.notice_period_days is not None else settings.default_notice_days
    notice_start = inp.resignation_date or employee.notice_start_date
    if notice_start is None:
        served = 0
        if notice_period:
            warnings.append("No resignation or notice start date: notice served is taken as 0 days.")
    else:
        served = max((lwd - notice_start).days + 1, 0)
    amount, basis, shortfall = notice_recovery(notice_period or 0, served, monthly_gross,
                                               inp.notice_recovery_waived, inp.waiver_reason)
    if notice_period:
        lines.append(_line("NOTICE_RECOVERY", "Notice pay recovery", DEDUCTION, amount, basis))

    # (e) outstanding advances
    advance_rows = []
    for advance in open_advances(db, employee.id):
        left = adv.outstanding(advance)
        if left > 0:
            advance_rows.append({"id": advance.id, "outstanding": float(left), "amount": float(d(advance.amount))})
    if advance_rows:
        total = sum((d(a["outstanding"]) for a in advance_rows), ZERO)
        basis = "; ".join(f"advance #{a['id']} of {rs(a['amount'])}: {rs(a['outstanding'])} outstanding"
                          for a in advance_rows)
        lines.append(_line(adv.RECOVERY_CODE, "Salary advance recovery", DEDUCTION, total, basis))

    # (f) manual lines
    for line in manual_lines or []:
        lines.append(dict(line))

    totals = totals_of(lines)
    return {
        "lines": lines,
        "warnings": warnings,
        "notice_period_days": notice_period or 0,
        "notice_served_days": served,
        "notice_shortfall_days": shortfall,
        "lop_days": float(lop),
        "lop_source": lop_source,
        "service": {"years": years, "months": months, "days": days, "label": service_label(years, months, days)},
        "basis": {
            "monthly_basic_da": float(monthly_basic_da), "monthly_gross": float(monthly_gross),
            "basic_da_codes": sorted(basic_da_codes), "encashment_basis": basis_code,
            "encashment_day_rate": float(day_rate), "encashment": encashment, "gratuity_years": counted,
            "gratuity_cap": float(settings.gratuity_cap) if settings.gratuity_cap is not None else None,
            "pay_group_code": group.code if group else None, "final_month": final_month,
            "advances": advance_rows, "service": {"years": years, "months": months, "days": days},
            "notice_shortfall_days": shortfall, "lop_source": lop_source,
        },
        **totals,
    }


def totals_of(lines: list[dict]) -> dict:
    earnings = q2(sum((d(ln["amount"]) for ln in lines if ln["type"] == EARNING), ZERO))
    deductions = q2(sum((d(ln["amount"]) for ln in lines if ln["type"] == DEDUCTION), ZERO))
    return {"total_earnings": earnings, "total_deductions": deductions, "net_payable": earnings - deductions}


def manual_line(label: str, kind: str, amount, notes: Optional[str]) -> dict:
    if kind not in (EARNING, DEDUCTION):
        raise SettlementError("type must be EARNING or DEDUCTION")
    if not (label or "").strip():
        raise SettlementError("label is required")
    if d(amount) <= 0:
        raise SettlementError("amount must be more than 0")
    code = "MANUAL_EARNING" if kind == EARNING else "MANUAL_DEDUCTION"
    return _line(code, label.strip(), kind, d(amount), notes or "Entered by HR", manual=True, notes=notes,
                 line_id=f"M{uuid.uuid4().hex[:8]}")


def apply_result(settlement: FinalSettlement, result: dict, user: Optional[AdminUser]) -> None:
    settlement.lines = result["lines"]
    settlement.warnings = result["warnings"]
    settlement.basis = {**result["basis"], "service_label": result["service"]["label"]}
    settlement.notice_period_days = result["notice_period_days"]
    settlement.notice_served_days = result["notice_served_days"]
    settlement.total_earnings = result["total_earnings"]
    settlement.total_deductions = result["total_deductions"]
    settlement.net_payable = result["net_payable"]
    settlement.calculated_by = getattr(user, "username", None)
    settlement.calculated_at = datetime.now(timezone.utc)


def inputs_of(settlement: FinalSettlement) -> Inputs:
    return Inputs(
        employee_id=settlement.employee_id, last_working_day=settlement.last_working_day,
        resignation_date=settlement.resignation_date, notice_period_days=settlement.notice_period_days,
        notice_recovery_waived=settlement.notice_recovery_waived, waiver_reason=settlement.waiver_reason,
        lop_days=settlement.lop_days, monthly_basic_da_override=settlement.monthly_basic_da_override,
        monthly_gross_override=settlement.monthly_gross_override, remarks=settlement.remarks,
    )


def recalculate(db: Session, settlement: FinalSettlement, user: Optional[AdminUser]) -> None:
    manual = [ln for ln in settlement.lines or [] if ln.get("manual")]
    result = calculate(db, settlement.employee, inputs_of(settlement), manual)
    apply_result(settlement, result, user)


# --- approval -----------------------------------------------------------------

def apply_approval(db: Session, settlement: FinalSettlement, user: AdminUser) -> dict:
    """Leaver status and date, login disabled, advances recovered and closed,
    encashed leave debited. Returns what changed (for the activity entry)."""
    from app.services import audit

    employee = settlement.employee
    login = db.query(AdminUser).filter(AdminUser.employee_id == employee.id).first()
    if login is not None and login.id == user.id:
        raise SettlementError("You cannot approve your own final settlement.", 403)

    expected = {a["id"]: d(a["outstanding"]) for a in (settlement.basis or {}).get("advances", [])}
    current = {a.id: adv.outstanding(a) for a in open_advances(db, employee.id) if adv.outstanding(a) > 0}
    line_total = sum((d(ln["amount"]) for ln in settlement.lines or [] if ln["code"] == adv.RECOVERY_CODE), ZERO)
    if expected != current or line_total != sum(expected.values(), ZERO):
        raise SettlementError("The employee's salary advances changed since this settlement was calculated; "
                              "recalculate it first.", 409)

    month = f"{settlement.last_working_day.year:04d}-{settlement.last_working_day.month:02d}"
    closed = []
    for advance in open_advances(db, employee.id):
        left = adv.outstanding(advance)
        if left > 0:
            recovery = AdvanceRecovery(settlement_id=settlement.id, amount=left, month=month, status=RECOVERY_FINAL,
                                       note=f"Final settlement #{settlement.id}")
            advance.recoveries.append(recovery)
            db.add(recovery)
        advance.status = ADVANCE_CLOSED
        advance.closed_on = settlement.last_working_day
        advance.closed_by = user.username
        advance.close_note = f"Recovered in final settlement #{settlement.id}"
        closed.append(advance.id)
        audit.record(db, user, "salary_advance.close", entity_type="salary_advance", entity_id=advance.id,
                     employee_id=employee.id,
                     summary=f"Closed salary advance #{advance.id}: {rs(left)} recovered in final settlement "
                             f"#{settlement.id}", details={"settlement_id": settlement.id, "recovered": float(left)})

    for row in (settlement.basis or {}).get("encashment", []):
        if not any(ln["code"] == f"LEAVE_ENC_{row['code']}" for ln in settlement.lines or []):
            continue
        db.add(LeaveLedger(
            employee_id=employee.id, leave_type_id=row["leave_type_id"], leave_year=row["leave_year"],
            entry_type=ENTRY_ADJUSTMENT, days=-d(row["days"]), reference_type=REF_FINAL_SETTLEMENT,
            reference_id=str(settlement.id), note=f"Encashed in final settlement #{settlement.id}",
            created_by=user.id,
        ))

    before = {"status": employee.status, "date_of_leaving": employee.date_of_leaving}
    employee.date_of_leaving = settlement.last_working_day
    employee.status = LEAVER_STATUS
    if employee.notice_start_date is None and settlement.resignation_date is not None:
        employee.notice_start_date = settlement.resignation_date
    login_disabled = False
    if login is not None and login.is_active:
        login.is_active = False
        login_disabled = True
    return {"employee": audit.changes(before, {"status": employee.status,
                                               "date_of_leaving": employee.date_of_leaving}),
            "login_disabled": login_disabled, "advances_closed": closed}
