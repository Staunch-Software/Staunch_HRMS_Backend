"""Read-only compensation lookup for an Appointment Letter.

Canonical source: the employee's effective-dated pay profile (EmployeePayProfile)
and its pay group, evaluated by the existing payroll calculation for one full
month (no LOP, overtime, ad-hoc inputs, TDS or advances). Nothing is written and
no payroll rule is changed here; the legacy component-based salary structure is
used only when the employee has no pay profile.

The calculated lines are mapped onto the CTC policy in hr_input:
    earnings            statutory tag BASIC / HRA / SPECIAL, everything else -> other allowances
    employer costs      tag PF_ER / ESI_ER, everything else -> other employer benefits
    employee deductions tag PF_EE / ESI_EE; other deductions are returned for reference only
"""

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.pay_group import EmployeePayProfile, PayGroup
from app.models.salary_component import SalaryComponent
from app.services.payroll_engine.formula.scope import resolve_flag
from app.services.payroll_engine.pay_group_runner import resolve_pay_profile
from app.services.payroll_engine.pay_groups import PayGroupCalculationError, PayGroupParamsError, PayInputs
from app.services.payroll_engine.pay_groups import calculate_for_group
from app.services.payroll_engine.pay_groups.base import DEDUCTION, EARNING, EMPLOYER_COST, ROUND_OFF_CODE, q2
from app.services.salary_structure_resolver import resolve_salary_structure

SOURCE_PROFILE = "PAYROLL_PROFILE"
SOURCE_STRUCTURE = "PAYROLL_STRUCTURE"

STATUS_OK = "OK"
STATUS_NONE = "NO_PAYROLL_PROFILE"
STATUS_NO_PROFILE_ON_DATE = "NO_PROFILE_ON_DATE"
STATUS_ERROR = "CALCULATION_ERROR"

BASIS = (
    "One full month at the pay group's standard days: no LOP, overtime, ad-hoc inputs, "
    "TDS or advances."
)
FIELD_LABELS = {
    "basic": "Basic Salary", "hra": "HRA", "special_allowance": "Special Allowance",
    "other_allowances": "Other Allowances", "employer_pf": "Employer PF",
    "employer_esi": "Employer ESI", "other_employer_benefits": "Other Employer Benefits",
    "employee_pf": "Employee PF", "employee_esi": "Employee ESI",
}
_EARNING_TAGS = {"BASIC": "basic", "HRA": "hra", "SPECIAL": "special_allowance"}
_EMPLOYER_TAGS = {"PF_ER": "employer_pf", "ESI_ER": "employer_esi"}
_DEDUCTION_TAGS = {"PF_EE": "employee_pf", "ESI_EE": "employee_esi"}
_EXCLUDED_EARNING_TAGS = {"OT"}


def _candidate_profiles(db: Session, employee_id: int, as_of: date) -> list[dict]:
    """The employee's other pay profiles, offered to HR for an explicit choice (never auto-selected)."""
    rows = (
        db.query(EmployeePayProfile).filter(EmployeePayProfile.employee_id == employee_id)
        .order_by(EmployeePayProfile.effective_from.desc(), EmployeePayProfile.id.desc()).limit(20).all()
    )
    groups = {g.id: g for g in db.query(PayGroup).filter(PayGroup.id.in_({r.pay_group_id for r in rows})).all()} if rows else {}
    return [{
        "id": r.id,
        "pay_group_code": groups[r.pay_group_id].code if r.pay_group_id in groups else None,
        "pay_group_name": groups[r.pay_group_id].name if r.pay_group_id in groups else None,
        "effective_from": r.effective_from.isoformat(),
        "effective_to": r.effective_to.isoformat() if r.effective_to else None,
        "relation": "AFTER_DATE" if r.effective_from > as_of else "BEFORE_DATE",
    } for r in rows]

def _empty(status: str, message: str, as_of: date, **extra) -> dict:
    return {
        "source": None, "status": status, "message": message, "as_of": as_of.isoformat(),
        "fields": {}, "amounts": {}, "availability": {}, "components": [], "other_deductions": [],
        "skipped_components": [], "warnings": [], "payroll_ctc": None, "basis": BASIS, **extra,
    }


def _classify(result) -> tuple[dict, list, list, list, Optional[Decimal]]:
    amounts = {key: Decimal("0") for key in FIELD_LABELS}
    present: set[str] = set()
    components, other_deductions = [], []
    payroll_ctc = None
    for line in result.lines:
        tag = getattr(line, "statutory_tag", None)
        if tag == "CTC":
            payroll_ctc = q2(line.amount)
        amount = q2(line.amount)
        if line.kind == EARNING:
            if line.code == ROUND_OFF_CODE or tag in _EXCLUDED_EARNING_TAGS:
                continue
            target = _EARNING_TAGS.get(tag, "other_allowances")
        elif line.kind == EMPLOYER_COST:
            target = _EMPLOYER_TAGS.get(tag, "other_employer_benefits")
        elif line.kind == DEDUCTION:
            target = _DEDUCTION_TAGS.get(tag)
            if target is None:
                other_deductions.append({"code": line.code, "name": line.label, "amount": str(amount)})
                continue
        else:
            continue
        amounts[target] += amount
        present.add(target)
        components.append({"code": line.code, "name": line.label, "amount": str(amount), "mapped_to": target})
    return amounts, components, other_deductions, sorted(present), payroll_ctc


def _flags(profile: EmployeePayProfile, employee: Employee, group: PayGroup) -> dict:
    """pf/esi applicability exactly as the payroll calculation resolves it."""
    definition = group.definition if isinstance(group.definition, dict) else {}
    return {
        name: resolve_flag(profile, employee, name, bool(definition.get(f"{name}_applicable_default", False)))
        for name in ("pf", "esi")
    }


def _availability(present: list[str], flags: dict) -> dict:
    result = {}
    for key in FIELD_LABELS:
        if key in present:
            result[key] = "AVAILABLE"
        elif key in ("employer_pf", "employee_pf") and flags.get("pf") is False:
            result[key] = "NOT_APPLICABLE"
        elif key in ("employer_esi", "employee_esi") and flags.get("esi") is False:
            result[key] = "NOT_APPLICABLE"
        else:
            result[key] = "NOT_IN_PAY_GROUP"
    return result


def _from_profile(db: Session, employee: Employee, profile: EmployeePayProfile, via: str, as_of: date) -> dict:
    group = db.get(PayGroup, profile.pay_group_id)
    reference = {
        "id": profile.id, "pay_group_code": group.code if group else None,
        "pay_group_name": group.name if group else None,
        "effective_from": profile.effective_from.isoformat(),
        "effective_to": profile.effective_to.isoformat() if profile.effective_to else None,
    }
    if group is None:
        return _empty(STATUS_ERROR, "The employee's pay group no longer exists.", as_of, profile=reference)
    warnings = []
    if not group.is_active:
        warnings.append(f"Pay group {group.code} is inactive.")
    confirmation = None
    if via == "CONFIRMED":
        in_force = profile.effective_from <= as_of and (profile.effective_to is None or profile.effective_to >= as_of)
        if not in_force:
            warnings.append(
                f"HR-selected pay profile (effective {profile.effective_from.isoformat()}) was not in force on "
                f"{as_of.isoformat()}. Confirm that this salary is the approved one for this letter."
            )
        confirmation = {"confirmed_profile_id": profile.id, "requested_as_of": as_of.isoformat(),
                        "profile_in_force_on_requested_date": in_force}
    try:
        result = calculate_for_group(group, profile, employee, PayInputs())
    except (PayGroupCalculationError, PayGroupParamsError) as exc:
        return _empty(STATUS_ERROR, f"Payroll could not calculate this employee: {exc}", as_of,
                      profile=reference, warnings=warnings)
    amounts, components, other_deductions, present, payroll_ctc = _classify(result)
    if "basic" not in present or amounts["basic"] <= 0:
        warnings.append("The pay group produced no Basic component for this employee; enter Basic Salary manually.")
    gross = sum(amounts[k] for k in ("basic", "hra", "special_allowance", "other_allowances"))
    policy_ctc = gross + sum(amounts[k] for k in ("employer_pf", "employer_esi", "other_employer_benefits"))
    if payroll_ctc is not None and payroll_ctc != policy_ctc:
        warnings.append(
            f"Payroll reports a monthly CTC of {payroll_ctc}; the Appointment Letter CTC policy gives "
            f"{policy_ctc}. The letter follows the CTC policy."
        )
    if other_deductions:
        warnings.append(
            "Other payroll deductions (" + ", ".join(d["name"] for d in other_deductions)
            + ") are shown for reference and are not part of the letter."
        )
    flags = _flags(profile, employee, group)
    return {
        "source": SOURCE_PROFILE, "status": STATUS_OK, "message": "", "as_of": as_of.isoformat(),
        "profile": reference, "basis": BASIS, "confirmation": confirmation,
        "calculated_at": datetime.now(timezone.utc).isoformat(),
        "fields": {k: str(v) for k, v in amounts.items() if v > 0},
        "amounts": {k: str(v) for k, v in amounts.items()},
        "availability": _availability(present, flags),
        "flags": {"pf_applicable": flags["pf"], "esi_applicable": flags["esi"]},
        "components": components, "other_deductions": other_deductions, "skipped_components": [],
        "warnings": warnings + list(result.warnings), "payroll_ctc": str(payroll_ctc) if payroll_ctc is not None else None,
    }


def _from_structure(db: Session, employee: Employee, as_of: date) -> Optional[dict]:
    """Legacy component-based salary structure; only used when there is no pay profile."""
    rows = resolve_salary_structure(db, employee.id, as_of)
    if not rows:
        return None
    amounts = {key: Decimal("0") for key in FIELD_LABELS}
    components, skipped = [], []
    for row in rows:
        component = db.get(SalaryComponent, row.salary_component_id)
        if component is None or component.component_type != "Earning":
            continue
        amount = row.value_override
        if amount is None and (component.calculation_method or "").lower() in ("", "fixed", "fixed amount", "flat amount"):
            try:
                amount = Decimal(str(component.value)) if component.value not in (None, "") else None
            except InvalidOperation:
                amount = None
        if amount is None:
            skipped.append(component.name)
            continue
        code = (component.code or "").upper()
        target = "basic" if code == "BASIC" else "hra" if code == "HRA" else (
            "special_allowance" if code.startswith("SPECIAL") else "other_allowances")
        amounts[target] += Decimal(str(amount))
        components.append({"code": code, "name": component.name, "amount": str(amount), "mapped_to": target})
    present = sorted({c["mapped_to"] for c in components})
    return {
        "source": SOURCE_STRUCTURE, "status": STATUS_OK, "message": "", "as_of": as_of.isoformat(),
        "profile": None, "basis": "Fixed earning components of the salary structure.",
        "calculated_at": datetime.now(timezone.utc).isoformat(),
        "fields": {k: str(v) for k, v in amounts.items() if v > 0},
        "amounts": {k: str(v) for k, v in amounts.items()},
        "availability": _availability(present, {}), "flags": {},
        "components": components, "other_deductions": [], "skipped_components": skipped,
        "warnings": ["Employer and employee statutory amounts are not part of the salary structure."],
        "payroll_ctc": None,
    }


def resolve_compensation(
    db: Session, employee: Employee, as_of: Optional[date] = None, profile_id: Optional[int] = None,
) -> dict:
    """Compensation for the letter's effective date (default: the joining date, else today).

    Only a profile in force on that date is used automatically. If none is, nothing is filled in and the
    employee's other profiles are returned so HR can pick one explicitly via `profile_id`.
    """
    as_of = as_of or employee.date_of_joining or date.today()
    if profile_id is not None:
        profile = db.get(EmployeePayProfile, profile_id)
        if profile is None or profile.employee_id != employee.id:
            return _empty(STATUS_ERROR, "The selected pay profile does not belong to this employee.", as_of)
        return _from_profile(db, employee, profile, "CONFIRMED", as_of)
    profile = resolve_pay_profile(db, employee.id, as_of)
    if profile is not None:
        return _from_profile(db, employee, profile, "REQUESTED_DATE", as_of)
    legacy = _from_structure(db, employee, as_of)
    if legacy is not None:
        return legacy
    candidates = _candidate_profiles(db, employee.id, as_of)
    if candidates:
        return _empty(
            STATUS_NO_PROFILE_ON_DATE,
            f"No pay profile was in force on {as_of.isoformat()}, so no salary has been filled in. Payroll "
            "records were not changed. Choose the correct effective date, select an approved profile below "
            "and confirm it, or enter the compensation manually.",
            as_of, candidates=candidates,
        )
    return _empty(
        STATUS_NONE,
        "This employee has no pay profile or salary structure in Payroll. Set one up in Payroll "
        "(Employee > Pay profile), or enter the compensation manually.",
        as_of,
    )


def verified_reference(db: Session, employee: Employee, compensation: dict) -> dict:
    """Replace client-supplied PF/ESI flags with the ones payroll resolves for the referenced profile."""
    reference = compensation.get("payroll_reference") if isinstance(compensation, dict) else None
    if not isinstance(reference, dict):
        return compensation
    profile_ref = reference.get("profile") if isinstance(reference.get("profile"), dict) else {}
    profile = db.get(EmployeePayProfile, profile_ref.get("id")) if isinstance(profile_ref.get("id"), int) else None
    cleaned = {k: v for k, v in reference.items() if k != "flags"}
    if profile is not None and profile.employee_id == employee.id:
        group = db.get(PayGroup, profile.pay_group_id)
        if group is not None:
            flags = _flags(profile, employee, group)
            cleaned["flags"] = {"pf_applicable": flags["pf"], "esi_applicable": flags["esi"]}
    return {**compensation, "payroll_reference": cleaned}