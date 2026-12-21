"""Saving an employee's pay profile, shared by the employee screen
(PUT /employees/{id}/pay-profile) and the pay profile Excel import.

A save creates a new effective-dated profile; the profile currently open (no
effective_to) is closed the day before the new one starts. History is never
edited in place, so past runs stay reproducible. For a FORMULA group the
employee custom fields are checked against the definition and a full month is
test-calculated: any error is reported."""
from datetime import date, timedelta
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.pay_group import EmployeePayProfile, PayGroup
from app.services import audit
from app.services.payroll_engine.pay_groups import validate_profile_for_group
from app.services.reporting import employee_full_name

PROFILE_VALUE_FIELDS = ("monthly_salary", "daily_wage", "skill_level", "pf_applicable", "esi_applicable", "pf_cap",
                        "fixed_monthly_amount", "extra")
AUDIT_FIELDS = ("pay_group_id",) + PROFILE_VALUE_FIELDS + ("effective_from",)


class PayProfileError(ValueError):
    pass


def open_profiles(db: Session, employee_id: int) -> list[EmployeePayProfile]:
    return (
        db.query(EmployeePayProfile)
        .filter(EmployeePayProfile.employee_id == employee_id, EmployeePayProfile.effective_to.is_(None))
        .all()
    )


def current_profile(db: Session, employee_id: int) -> Optional[EmployeePayProfile]:
    profiles = open_profiles(db, employee_id)
    return max(profiles, key=lambda p: p.effective_from) if profiles else None


def _validated_profile(employee_id: int, group: PayGroup, effective_from: date, effective_to: Optional[date],
                       values: dict[str, Any]) -> EmployeePayProfile:
    if not group.is_active:
        raise PayProfileError(f"Pay group {group.code} is inactive")
    profile = EmployeePayProfile(employee_id=employee_id, pay_group_id=group.id, effective_from=effective_from,
                                 effective_to=effective_to, **{"extra": {}, **values})
    errors = validate_profile_for_group(group, profile)
    if errors:
        raise PayProfileError(f"Invalid pay profile for {group.code}: " + "; ".join(errors))
    return profile


def _lock_employee(db: Session, employee_id: int) -> None:
    db.query(Employee.id).filter(Employee.id == employee_id).with_for_update().one()


def check_profile(db: Session, employee_id: int, group: PayGroup, effective_from: date,
                  values: dict[str, Any]) -> EmployeePayProfile:
    """The new (unsaved) profile, or PayProfileError with the reason."""
    profile = _validated_profile(employee_id, group, effective_from, None, values)
    for previous in open_profiles(db, employee_id):
        if effective_from < previous.effective_from:
            raise PayProfileError(
                f"effective_from {effective_from} is before the current profile's "
                f"effective_from {previous.effective_from}"
            )
    overlap = (
        db.query(EmployeePayProfile.id)
        .filter(EmployeePayProfile.employee_id == employee_id, EmployeePayProfile.effective_to.is_not(None),
                EmployeePayProfile.effective_to >= EmployeePayProfile.effective_from,
                EmployeePayProfile.effective_to >= effective_from)
        .first()
    )
    if overlap:
        raise PayProfileError("The new pay profile would overlap an existing historical profile")
    return profile


def save_profile(db: Session, employee: Employee, group: PayGroup, effective_from: date, values: dict[str, Any],
                 user, note: Optional[str] = None) -> EmployeePayProfile:
    """Checks, closes the open profile(s) and adds the new one, with an
    activity entry. Does not commit."""
    _lock_employee(db, employee.id)
    new_profile = check_profile(db, employee.id, group, effective_from, values)
    employee.pay_setup_pending = False
    previous_rows = open_profiles(db, employee.id)
    for previous in previous_rows:
        # Same-day replacement leaves the old row as an empty range (kept for audit).
        previous.effective_to = effective_from - timedelta(days=1)
    previous_profile = max(previous_rows, key=lambda p: p.effective_from) if previous_rows else None
    diff = audit.changes(audit.snapshot(previous_profile, fields=AUDIT_FIELDS),
                         audit.snapshot(new_profile, fields=AUDIT_FIELDS))
    db.add(new_profile)
    summary = (f"Set pay profile of {employee_full_name(employee) or employee.employee_code} to "
               f"{group.code} from {effective_from:%d %b %Y}")
    if note:
        summary += f" ({note})"
    audit.record(db, user, "pay_profile.update", entity_type="pay_profile", employee_id=employee.id,
                 summary=summary, details=diff)
    db.flush()
    return new_profile


def save_historical_profile(db: Session, employee: Employee, group: PayGroup, effective_from: date,
                            effective_to: date, values: dict[str, Any], user,
                            note: Optional[str] = None) -> EmployeePayProfile:
    """Insert a closed past interval without changing existing profiles. Does not commit."""
    if effective_from > effective_to:
        raise PayProfileError("effective_from must not be after effective_to")
    if effective_to >= date.today():
        raise PayProfileError("A historical profile must end before today")
    _lock_employee(db, employee.id)
    profile = _validated_profile(employee.id, group, effective_from, effective_to, values)
    overlap = (
        db.query(EmployeePayProfile.id)
        .filter(
            EmployeePayProfile.employee_id == employee.id,
            EmployeePayProfile.effective_from <= effective_to,
            (EmployeePayProfile.effective_to.is_(None)) | (EmployeePayProfile.effective_to >= effective_from),
            (EmployeePayProfile.effective_to.is_(None))
            | (EmployeePayProfile.effective_to >= EmployeePayProfile.effective_from),
        )
        .first()
    )
    if overlap:
        raise PayProfileError("The historical pay profile overlaps an existing profile")
    db.add(profile)
    db.flush()
    summary = (f"Added historical pay profile of {employee_full_name(employee) or employee.employee_code} to "
               f"{group.code} from {effective_from:%d %b %Y} to {effective_to:%d %b %Y}")
    if note:
        summary += f" ({note})"
    audit.record(db, user, "pay_profile.create_historical", entity_type="pay_profile", entity_id=profile.id,
                 employee_id=employee.id, summary=summary,
                 details=audit.changes({}, audit.snapshot(profile, fields=AUDIT_FIELDS + ("effective_to",))))
    db.flush()
    return profile
