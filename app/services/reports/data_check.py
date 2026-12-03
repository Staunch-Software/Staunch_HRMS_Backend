"""Employee data check: what is missing or wrong on active employees'
records, as blocking (stops payroll or the bank transfer) or warning (a
statutory file, approvals or notifications will be affected)."""
from collections import defaultdict
from datetime import date, timedelta
from typing import Optional

from sqlalchemy.orm import Session, joinedload

from app.core.crypto import hmac_hash
from app.models.employee import Employee, EmployeeBankAccount
from app.models.org import Department
from app.models.pay_group import EmployeePayProfile
from app.models.payroll_run import PayrollRun, PayrollRunLineItem
from app.models.salary_structure import EmployeeSalaryStructureAssignment
from app.models.user import AdminUser
from app.services.reports.common import (
    ACCOUNT_RE, IFSC_RE, IP_RE, PAN_RE, UAN_RE, FINAL_STATUSES, PROVISIONAL_STATUSES, breakdown_sum, full_name,
    statutory_codes,
)

BLOCKING = "blocking"
WARNING = "warning"
ISSUES = {
    "no_joining_date": (BLOCKING, "Date of joining missing"),
    "no_pay_group": (BLOCKING, "No pay group or salary structure"),
    "no_bank_account": (BLOCKING, "Bank account missing"),
    "invalid_bank_account": (BLOCKING, "Bank account number invalid"),
    "invalid_ifsc": (BLOCKING, "IFSC missing or invalid"),
    "duplicate_bank_account": (BLOCKING, "Bank account shared with another employee"),
    "no_pan": (WARNING, "PAN missing"),
    "invalid_pan": (WARNING, "PAN format invalid"),
    "no_uan": (WARNING, "PF deducted but UAN missing"),
    "invalid_uan": (WARNING, "UAN not 12 digits"),
    "no_esi_number": (WARNING, "ESI applicable but IP number missing"),
    "invalid_esi_number": (WARNING, "ESI IP number not 10 digits"),
    "no_department": (WARNING, "Department missing"),
    "department_no_manager": (WARNING, "Department has no manager"),
    "manager_no_login": (WARNING, "Department manager has no login"),
    "no_work_location": (WARNING, "Work location missing"),
    "no_date_of_birth": (WARNING, "Date of birth missing"),
    "no_email": (WARNING, "Email missing"),
}
# Not checked for employees exempt from payroll / from approvals.
PAYROLL_ISSUES = frozenset({
    "no_pay_group", "no_bank_account", "invalid_bank_account", "invalid_ifsc", "duplicate_bank_account", "no_pan",
    "invalid_pan", "no_uan", "invalid_uan", "no_esi_number", "invalid_esi_number", "no_work_location",
    "no_date_of_birth",
})
APPROVAL_ISSUES = frozenset({"department_no_manager", "manager_no_login"})


def _latest_lines(db: Session, as_of: date) -> dict[int, PayrollRunLineItem]:
    """Each employee's line from their most recent counted run of the last
    six months."""
    rows = (db.query(PayrollRunLineItem)
            .join(PayrollRun, PayrollRunLineItem.payroll_run_id == PayrollRun.id)
            .filter(PayrollRun.status.in_(FINAL_STATUSES + PROVISIONAL_STATUSES),
                    PayrollRun.period_end >= as_of - timedelta(days=186),
                    PayrollRunLineItem.status == "Included")
            .order_by(PayrollRun.period_end.asc(), PayrollRun.id.asc()))
    return {line.employee_id: line for line in rows}


def data_check(db: Session, as_of: Optional[date] = None) -> dict:
    as_of = as_of or date.today()
    employees = (db.query(Employee)
                 .options(joinedload(Employee.department), joinedload(Employee.work_location))
                 .filter(Employee.status == "Active").order_by(Employee.employee_code).all())
    ids = [e.id for e in employees]

    structure_ids = {sid for (sid,) in db.query(EmployeeSalaryStructureAssignment.employee_id).filter(
        EmployeeSalaryStructureAssignment.effective_from <= as_of,
        (EmployeeSalaryStructureAssignment.effective_to.is_(None))
        | (EmployeeSalaryStructureAssignment.effective_to >= as_of))}
    profiles = {}
    for profile in (db.query(EmployeePayProfile).options(joinedload(EmployeePayProfile.pay_group))
                    .filter(EmployeePayProfile.effective_from <= as_of,
                            (EmployeePayProfile.effective_to.is_(None)) | (EmployeePayProfile.effective_to >= as_of))
                    .order_by(EmployeePayProfile.effective_from.asc(), EmployeePayProfile.id.asc())):
        profiles[profile.employee_id] = profile
    profile_ids = set(profiles)

    accounts: dict[int, EmployeeBankAccount] = {}
    for account in (db.query(EmployeeBankAccount).filter(EmployeeBankAccount.is_active.is_(True))
                    .order_by(EmployeeBankAccount.is_primary.asc(), EmployeeBankAccount.id.asc())):
        accounts[account.employee_id] = account
    owners: dict[str, list[int]] = defaultdict(list)
    for employee_id, account in accounts.items():
        number = (account.account_number or "").strip()
        if number and employee_id in ids:
            owners[hmac_hash(number)].append(employee_id)

    logins = {eid for (eid,) in db.query(AdminUser.employee_id).filter(
        AdminUser.employee_id.isnot(None), AdminUser.is_active.is_(True))}
    managers = {d.id: d.manager_employee_id for d in db.query(Department)}
    codes = statutory_codes(db)
    latest = _latest_lines(db, as_of)
    by_code = {e.id: e.employee_code for e in employees}

    out = []
    counts = defaultdict(int)
    for employee in employees:
        issues = []
        skipped = (PAYROLL_ISSUES if employee.payroll_exempt else frozenset()) | (
            APPROVAL_ISSUES if employee.approval_exempt else frozenset())

        def add(code, detail=""):
            if code in skipped:
                return
            severity, label = ISSUES[code]
            issues.append({"code": code, "severity": severity, "label": label, "detail": detail})
            counts[code] += 1

        if employee.date_of_joining is None:
            add("no_joining_date")
        profile = profiles.get(employee.id)
        if employee.id not in profile_ids and employee.id not in structure_ids:
            add("no_pay_group", "Payroll runs skip employees without a pay group.")
        account = accounts.get(employee.id)
        if account is None:
            add("no_bank_account")
        else:
            if not ACCOUNT_RE.match((account.account_number or "").strip()):
                add("invalid_bank_account", "Must be 9 to 18 digits.")
            if not IFSC_RE.match((account.ifsc_code or "").strip().upper()):
                add("invalid_ifsc", "Expected 4 letters, 0, then 6 letters or digits.")
            number = (account.account_number or "").strip()
            shared = [by_code[i] for i in owners.get(hmac_hash(number), []) if i != employee.id] if number else []
            if shared:
                add("duplicate_bank_account", "Also used by " + ", ".join(sorted(shared)))
        pan = (employee.pan_number or "").strip().upper()
        if not pan:
            add("no_pan", "TDS is deducted at 20% without a PAN.")
        elif not PAN_RE.match(pan):
            add("invalid_pan", "Expected 5 letters, 4 digits, 1 letter.")
        line = latest.get(employee.id)
        pf_deducted = line is not None and breakdown_sum(line.computation_breakdown, codes.pf_ee, "Deduction") > 0
        pf_applicable = pf_deducted or employee.pf_applicable is True or (profile is not None and profile.pf_applicable)
        uan = (employee.uan_number or "").strip()
        if pf_applicable and not uan:
            add("no_uan", "Needed for the PF ECR file.")
        elif uan and not UAN_RE.match(uan):
            add("invalid_uan")
        esi_applicable = employee.esi_applicable is True or (profile is not None and profile.esi_applicable) or (
            line is not None and breakdown_sum(line.computation_breakdown, codes.esi_ee, "Deduction") > 0)
        ip = (employee.esi_number or "").strip()
        if esi_applicable and not ip:
            add("no_esi_number", "Needed for the ESI contribution file.")
        elif ip and not IP_RE.match(ip):
            add("invalid_esi_number")
        if employee.department_id is None:
            add("no_department")
        else:
            manager_id = managers.get(employee.department_id)
            if manager_id is None:
                add("department_no_manager", f"{employee.department.name}: leave requests go straight to HR.")
            elif manager_id not in logins and manager_id != employee.id:
                add("manager_no_login", f"{employee.department.name}: the manager cannot approve requests.")
        if employee.work_location_id is None:
            add("no_work_location", "Professional tax state comes from the work location.")
        if employee.date_of_birth is None:
            add("no_date_of_birth", "Needed for the PF age check.")
        if not (employee.work_email or "").strip() and not (employee.personal_email or "").strip():
            add("no_email", "Email notifications cannot be sent.")
        if issues:
            out.append({
                "id": employee.id, "employee_code": employee.employee_code, "name": full_name(employee),
                "department": employee.department.name if employee.department else None,
                "work_location": employee.work_location.name if employee.work_location else None,
                "pay_group": profile.pay_group.name if profile is not None and profile.pay_group else None,
                "blocking": sum(1 for i in issues if i["severity"] == BLOCKING),
                "warnings": sum(1 for i in issues if i["severity"] == WARNING),
                "issues": issues,
            })

    by_issue = [{"code": code, "severity": severity, "label": label, "count": counts[code]}
                for code, (severity, label) in ISSUES.items() if counts[code]]
    return {
        "as_of": as_of.isoformat(),
        "summary": {
            "employees_checked": len(employees),
            "employees_with_issues": len(out),
            "employees_blocking": sum(1 for e in out if e["blocking"]),
            "by_issue": by_issue,
        },
        "employees": out,
    }
