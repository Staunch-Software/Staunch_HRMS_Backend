"""HR-side Appointment Letter inputs: Employee Master snapshot, compensation and terms.

Everything here is pure validation/normalisation; it never modifies Employee
Master or payroll records.

Approved CTC policy (recorded inside every compensation snapshot):
    Gross       = Basic + HRA + Special Allowance + Other Allowances
    Monthly CTC = Gross + Employer PF + Employer ESI + Other Employer Benefits
    Annual CTC  = Monthly CTC x 12
Employee PF and Employee ESI are deductions from the employee and are listed
separately; they are not part of CTC. PF/ESI amounts are accepted only when the
Employee Master marks the employee as PF/ESI applicable.
"""

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional

from sqlalchemy.orm import Session

from app.models.appointment_letter import (
    LETTER_DRAFT,
    AppointmentLetter,
    AppointmentLetterVersion,
)
from app.models.employee import Employee
from app.models.user import AdminUser
from app.services.reporting import employee_full_name

CTC_POLICY = (
    "Monthly CTC = Gross (Basic + HRA + Special Allowance + Other Allowances) + Employer PF "
    "+ Employer ESI + Other Employer Benefits. Annual CTC = Monthly CTC x 12. "
    "Employee PF and ESI are deductions and are not part of CTC."
)
MIN_OVERRIDE_REASON = 10
MAX_AMOUNT = Decimal("1000000000")
CENT = Decimal("0.01")

# Employee Master fields an Appointment Letter cannot be created without.
REQUIRED_EMPLOYEE_FIELDS = (
    ("name", "Employee name"),
    ("employee_code", "Employee ID"),
    ("designation", "Designation"),
    ("department", "Department"),
    ("joining_date", "Date of Joining"),
    ("work_location", "Work Location"),
    ("employment_type", "Employment Type"),
)

REQUIRED_TERMS = (
    ("issue_date", "Issue date"),
    ("authorized_signatory_name", "Authorized signatory name"),
    ("authorized_signatory_title", "Authorized signatory title"),
)
TEXT_TERMS = (
    "probation_period", "notice_period", "working_hours",
    "authorized_signatory_name", "authorized_signatory_title", "work_location",
)
ALLOWED_TERMS = frozenset(TEXT_TERMS) | {"issue_date", "other_conditions", "terms_and_conditions", "terms"}

AMOUNT_FIELDS = (
    ("basic", "Basic Salary"),
    ("hra", "HRA"),
    ("special_allowance", "Special Allowance"),
    ("other_allowances", "Other Allowances"),
    ("employee_pf", "Employee PF"),
    ("employer_pf", "Employer PF"),
    ("employee_esi", "Employee ESI"),
    ("employer_esi", "Employer ESI"),
    ("other_employer_benefits", "Other Employer Benefits"),
)
COMPENSATION_SOURCES = ("MANUAL", "PAYROLL_STRUCTURE", "PAYROLL_PROFILE")
_REFERENCE_KEYS = (
    "as_of", "calculated_at", "basis", "profile", "flags", "payroll_ctc", "other_deductions", "warnings",
    "edited_after_import", "confirmation",
)
OPEN_STATUSES = ("DRAFT", "PENDING_MANAGER", "PENDING_HR", "APPROVED", "REJECTED")


class AppointmentLetterValidationError(ValueError):
    """Carries every problem found so HR can fix them in one pass."""

    def __init__(self, message: str, problems: list[dict]):
        super().__init__(message)
        self.problems = problems

    def detail(self) -> dict:
        return {"message": str(self), "problems": self.problems}


def _address(employee: Employee) -> Optional[str]:
    parts = [employee.address_line1, employee.address_line2, employee.city, employee.state,
             employee.postal_code, employee.country]
    structured = ", ".join(str(p).strip() for p in parts if p and str(p).strip())
    return structured or (employee.permanent_address or "").strip() or None


def employee_snapshot(employee: Employee) -> dict:
    """Frozen, JSON-safe copy of the Employee Master fields used by a letter."""
    manager = employee.reporting_manager
    return {
        "name": employee_full_name(employee),
        "employee_code": employee.employee_code,
        "father_spouse_name": employee.father_spouse_name,
        "personal_email": employee.personal_email,
        "work_email": employee.work_email,
        "mobile_number": employee.mobile_number,
        "address": _address(employee),
        "designation": employee.designation.name if employee.designation else None,
        "department": employee.department.name if employee.department else None,
        "joining_date": employee.date_of_joining.isoformat() if employee.date_of_joining else None,
        "work_location": employee.work_location.name if employee.work_location else None,
        "employment_type": employee.employment_type,
        "client": employee.client,
        "client_branch": employee.client_branch,
        "contract_start_date": employee.contract_start_date.isoformat() if employee.contract_start_date else None,
        "contract_end_date": employee.contract_end_date.isoformat() if employee.contract_end_date else None,
        "reporting_manager": employee.reporting_manager_name,
        "reporting_manager_id": manager.id if manager else None,
        "reporting_manager_code": manager.employee_code if manager else None,
        "pf_applicable": employee.pf_applicable,
        "esi_applicable": employee.esi_applicable,
        "employee_status": employee.status,
        "snapshot_taken_at": datetime.now(timezone.utc).isoformat(),
    }


def missing_employee_fields(snapshot: Mapping[str, Any]) -> list[dict]:
    return [
        {"field": key, "label": label,
         "message": f"{label} is missing in Employee Master. Update the employee record and select the employee again."}
        for key, label in REQUIRED_EMPLOYEE_FIELDS
        if not str(snapshot.get(key) or "").strip()
    ]


def require_employee_fields(snapshot: Mapping[str, Any]) -> None:
    problems = missing_employee_fields(snapshot)
    if problems:
        raise AppointmentLetterValidationError(
            "Employee Master is missing information required for an Appointment Letter: "
            + ", ".join(p["label"] for p in problems) + ".",
            problems,
        )


def _problem(field: str, message: str) -> dict:
    return {"field": field, "message": message}


def _amount(value: Any, field: str, label: str, problems: list[dict]) -> Decimal:
    if value is None or (isinstance(value, str) and not value.strip()):
        return Decimal("0")
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        problems.append(_problem(field, f"{label} must be a number."))
        return Decimal("0")
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        problems.append(_problem(field, f"{label} must be a number."))
        return Decimal("0")
    if not amount.is_finite() or amount < 0 or amount > MAX_AMOUNT:
        problems.append(_problem(field, f"{label} must be between 0 and {MAX_AMOUNT:,}."))
        return Decimal("0")
    if amount != amount.quantize(CENT):
        problems.append(_problem(field, f"{label} cannot have more than two decimal places."))
        return Decimal("0")
    return amount.quantize(CENT)


def _row(name: str, monthly: Decimal) -> dict:
    return {"name": name, "monthly": str(monthly), "annual": str(monthly * 12)}


def normalize_compensation(raw: Any, snapshot: Mapping[str, Any]) -> dict:
    """Validate offered compensation and return the frozen compensation snapshot."""
    problems: list[dict] = []
    if not isinstance(raw, Mapping) or "basic" not in raw:
        raise AppointmentLetterValidationError(
            "Structured compensation is required.",
            [_problem("compensation", "Enter the compensation breakup, starting with Basic Salary.")],
        )
    currency = str(raw.get("currency") or "").strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        problems.append(_problem("currency", "Currency must be a three-letter code such as INR."))
    source = raw.get("source") or "MANUAL"
    if source not in COMPENSATION_SOURCES:
        problems.append(_problem("source", "Compensation source must be MANUAL or PAYROLL_STRUCTURE."))
    amounts = {key: _amount(raw.get(key), key, label, problems) for key, label in AMOUNT_FIELDS}
    if amounts["basic"] <= 0:
        problems.append(_problem("basic", "Basic Salary must be greater than zero."))
    # Payroll resolves PF/ESI as: pay-profile override > Employee Master > pay-group default. For
    # payroll-sourced compensation the flags resolved by the server for the referenced profile are
    # authoritative; otherwise Employee Master decides. Employee and employer PF are one applicability flag
    # here, but their amounts are separate fields and are never interchanged.
    reference = raw.get("payroll_reference") if isinstance(raw.get("payroll_reference"), Mapping) else None
    flags = (reference or {}).get("flags") if source == "PAYROLL_PROFILE" else None
    flags = flags if isinstance(flags, Mapping) else {}

    def applicable(name: str) -> bool:
        effective = flags.get(f"{name}_applicable")
        if isinstance(effective, bool):
            return effective
        return snapshot.get(f"{name}_applicable") is True

    def where(name: str) -> str:
        if isinstance(flags.get(f"{name}_applicable"), bool):
            return "resolved by Payroll for the selected pay profile"
        return "in Employee Master"

    if not applicable("pf") and (amounts["employee_pf"] or amounts["employer_pf"]):
        problems.append(_problem("employer_pf", f"PF is not applicable for this employee ({where('pf')})."))
    if not applicable("esi") and (amounts["employee_esi"] or amounts["employer_esi"]):
        problems.append(_problem("employer_esi", f"ESI is not applicable for this employee ({where('esi')})."))

    gross = amounts["basic"] + amounts["hra"] + amounts["special_allowance"] + amounts["other_allowances"]
    monthly_ctc = gross + amounts["employer_pf"] + amounts["employer_esi"] + amounts["other_employer_benefits"]
    for key, label, expected in (
        ("gross_monthly", "Gross salary", gross),
        ("monthly_ctc", "Monthly CTC", monthly_ctc),
        ("monthly_total", "Monthly CTC", monthly_ctc),
        ("annual_ctc", "Annual CTC", monthly_ctc * 12),
        ("annual_total", "Annual CTC", monthly_ctc * 12),
    ):
        supplied = raw.get(key)
        if supplied in (None, ""):
            continue
        value = _amount(supplied, key, label, problems)
        if value != expected:
            problems.append(_problem(key, f"{label} must equal {expected} under the CTC policy."))
    if problems:
        raise AppointmentLetterValidationError("The compensation details are invalid.", problems)

    labels = dict(AMOUNT_FIELDS)
    def rows(keys):
        return [_row(labels[k], amounts[k]) for k in keys if amounts[k] > 0 or k == "basic"]

    earnings = rows(("basic", "hra", "special_allowance", "other_allowances"))
    employer = rows(("employer_pf", "employer_esi", "other_employer_benefits"))
    deductions = rows(("employee_pf", "employee_esi"))
    normalized = {
        "structure_version": 1,
        "currency": currency,
        "source": source,
        "ctc_policy": CTC_POLICY,
        **{key: str(value) for key, value in amounts.items()},
        "gross_monthly": str(gross), "gross_annual": str(gross * 12),
        "monthly_ctc": str(monthly_ctc), "annual_ctc": str(monthly_ctc * 12),
        "monthly_total": str(monthly_ctc), "annual_total": str(monthly_ctc * 12),
        "earnings": earnings, "employer_contributions": employer, "employee_deductions": deductions,
    }
    normalized["monthly_components"] = [
        {"name": r["name"], "amount": r["monthly"]} for r in earnings + employer
    ]
    normalized["annual_components"] = [
        {"name": r["name"], "amount": r["annual"]} for r in earnings + employer
    ]
    if reference is not None:
        normalized["payroll_reference"] = {k: reference[k] for k in _REFERENCE_KEYS if k in reference}
    return normalized


def normalize_terms(raw: Any) -> dict:
    """Validate HR-entered employment terms for a template-generated letter."""
    problems: list[dict] = []
    if not isinstance(raw, Mapping):
        raise AppointmentLetterValidationError(
            "Employment terms are required.", [_problem("terms", "Enter the employment terms.")]
        )
    # Only HR-editable fields are kept; the fixed company clauses live in the approved template
    # and can never be supplied or overridden through this payload.
    terms = {key: value for key, value in raw.items() if key in ALLOWED_TERMS}
    for key in TEXT_TERMS:
        value = terms.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or len(value.strip()) > 200:
            problems.append(_problem(key, "Enter text of at most 200 characters."))
        else:
            terms[key] = value.strip()
    for key in ("other_conditions", "terms_and_conditions", "terms"):
        value = terms.get(key)
        if value is None or isinstance(value, str):
            if isinstance(value, str) and len(value) > 10000:
                problems.append(_problem(key, "Text is too long (maximum 10,000 characters)."))
        elif not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            problems.append(_problem(key, "Enter text."))
    issue_date = terms.get("issue_date")
    if issue_date:
        try:
            date.fromisoformat(str(issue_date))
        except ValueError:
            problems.append(_problem("issue_date", "Issue date must be a valid date."))
    for key, label in REQUIRED_TERMS:
        if not str(terms.get(key) or "").strip() and not any(p["field"] == key for p in problems):
            problems.append(_problem(key, f"{label} is required."))
    if problems:
        raise AppointmentLetterValidationError("The employment terms are invalid.", problems)
    return terms


def validate_template_inputs(snapshot: Mapping[str, Any], compensation: Any, terms: Any) -> tuple[dict, dict]:
    """Run every HR-input check, merging problems from all sections."""
    problems = missing_employee_fields(snapshot)
    results: list[dict] = []
    for check in (lambda: normalize_compensation(compensation, snapshot), lambda: normalize_terms(terms)):
        try:
            results.append(check())
        except AppointmentLetterValidationError as exc:
            problems += exc.problems
    if problems:
        raise AppointmentLetterValidationError("Complete the required Appointment Letter details.", problems)
    return results[0], results[1]


def open_letter_for_employee(db: Session, employee_id: int) -> Optional[AppointmentLetterVersion]:
    """Latest version of an employee's letter that is not yet published, if any."""
    letters = db.query(AppointmentLetter).filter(AppointmentLetter.employee_id == employee_id).all()
    for letter in letters:
        latest = max(letter.versions, key=lambda v: v.version_number, default=None)
        if latest is not None and latest.status in OPEN_STATUSES:
            return latest
    return None


def approver_candidates(db: Session, employee: Employee) -> list[dict]:
    """Active employees with an active login; the reporting manager is flagged."""
    users = db.query(AdminUser).filter(
        AdminUser.employee_id.isnot(None), AdminUser.is_active.is_(True)
    ).all()
    result = []
    for user in users:
        person = db.get(Employee, user.employee_id)
        if person is None or person.id == employee.id or person.status != "Active":
            continue
        result.append({
            "id": person.id, "name": employee_full_name(person),
            "employee_code": person.employee_code,
            "is_reporting_manager": person.id == employee.reporting_manager_id,
        })
    return sorted(result, key=lambda c: (not c["is_reporting_manager"], c["name"].lower()))


def check_approver(db: Session, employee: Employee, manager_id: int, override_reason: Optional[str]) -> bool:
    """Return True when the approver is an HR exception; raise when not allowed.

    The employee's reporting manager is the default approver. Anyone else is an
    HR exception that needs a recorded reason. In every case the approver must be
    another active employee who can sign in to review the letter.
    """
    manager = db.get(Employee, manager_id)
    problems: list[dict] = []
    if manager is None or manager.id == employee.id:
        problems.append(_problem("manager_employee_id", "Select a different, existing employee as approver."))
    else:
        if manager.status != "Active":
            problems.append(_problem("manager_employee_id", "The approver must be an active employee."))
        has_login = db.query(AdminUser.id).filter(
            AdminUser.employee_id == manager.id, AdminUser.is_active.is_(True)
        ).first()
        if has_login is None:
            problems.append(_problem(
                "manager_employee_id", "The approver has no active login and could not review the letter."
            ))
    is_exception = employee.reporting_manager_id != manager_id
    reason = (override_reason or "").strip()
    if not problems and is_exception and len(reason) < MIN_OVERRIDE_REASON:
        expected = employee.reporting_manager_name or "no reporting manager"
        problems.append(_problem(
            "manager_override_reason",
            f"The employee's reporting manager is {expected}. Choosing a different approver is an HR "
            f"exception and needs a reason of at least {MIN_OVERRIDE_REASON} characters.",
        ))
    if problems:
        raise AppointmentLetterValidationError(problems[0]["message"], problems)
    return is_exception


def revalidate_draft(version: AppointmentLetterVersion) -> None:
    """Guard submission: the frozen snapshots must still satisfy every HR-input rule."""
    if version.status != LETTER_DRAFT:
        return
    require_employee_fields(version.employee_details_snapshot or {})
    if version.source_type == "TEMPLATE":
        validate_template_inputs(
            version.employee_details_snapshot or {},
            version.compensation_snapshot, version.employment_terms_snapshot,
        )
