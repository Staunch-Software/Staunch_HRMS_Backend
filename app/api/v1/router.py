from fastapi import APIRouter, Depends

from app.api.v1 import (
    access_requests,
    approval_settings,
    appointment_letters,
    attendance,
    attendance_import,
    attendance_monthly,
    shifts,
    attendance_settings,
    audit_logs,
    auth,
    bank_change_admin,
    dashboard,
    data_imports,
    disbursement,
    email_senders,
    email_settings,
    hr_email,
    employee_exemptions,
    employee_import,
    employee_logins,
    employees,
    final_settlements,
    icici_bulk,
    icici_callback,
    integrations,
    leave_admin,
    me,
    me_bank_change,
    me_leave,
    me_mobile,
    me_regularization,
    me_resignation,
    me_wfh,
    mobile_attendance_admin,
    notifications,
    org,
    pay_groups,
    pay_schedules,
    payroll_import,
    payroll_run_uploads,
    payroll_runs,
    payroll_settings,
    payslip_emails,
    payslips,
    regularization_admin,
    reports,
    resignation_admin,
    salary_advances,
    salary_components,
    salary_structure,
    sign_in_settings,
    site,
    statutory,
    team_calendar,
    variable_inputs,
    wfh_admin,
)
from app.core.modules import require_module
from app.core.security import require_hr
from app.recruitment.routes import router as recruitment_router
from app.recruitment.setup import router as recruitment_setup_router

# Every router below is HR-only. Each still declares its own
# get_current_user dependency; require_hr adds the role check on top.
HR_ROUTERS = (
    access_requests,
    sign_in_settings,
    appointment_letters,
    audit_logs,
    reports,  # before employees: /employees/data-check must not hit /employees/{employee_id}
    employees,
    employee_exemptions,
    employee_import,
    data_imports,
    employee_logins,
    org,
    salary_components,
    pay_schedules,
    pay_groups,
    dashboard,
    salary_structure,
    statutory,
    variable_inputs,
    payroll_runs,
    payroll_run_uploads,
    payroll_import,
    disbursement,
    icici_bulk,
    attendance,
    attendance_import,
    attendance_settings,
    attendance_monthly,
    shifts,
    leave_admin,
    wfh_admin,
    regularization_admin,
    mobile_attendance_admin,
    approval_settings,
    payroll_settings,
    payslips,
    payslip_emails,
    email_senders,
    email_settings,
    hr_email,
    integrations,
    team_calendar,
    salary_advances,
    final_settlements,
    resignation_admin,
    bank_change_admin,
)

# Routers that belong to a module: 403 while the customer has it switched
# off (provider console). Routers not listed here are always available.
MODULE_OF = {
    "payroll": (salary_components, pay_schedules, pay_groups, salary_structure, statutory, variable_inputs,
                payroll_runs, payroll_run_uploads, payroll_import, disbursement, payroll_settings, payslips,
                payslip_emails, salary_advances, final_settlements, appointment_letters, bank_change_admin,
                me_bank_change),
    "leave": (leave_admin, wfh_admin, me_leave, me_wfh, team_calendar),
    "attendance": (attendance, attendance_import, attendance_settings, attendance_monthly, shifts,
                   mobile_attendance_admin, regularization_admin, me_regularization, me_mobile),
    "icici": (icici_bulk, icici_callback),
}
_MODULE_BY_ROUTER = {module.__name__: name for name, modules in MODULE_OF.items() for module in modules}


def _deps(module, *extra):
    name = _MODULE_BY_ROUTER.get(module.__name__)
    return [*extra, *([Depends(require_module(name))] if name else [])]


api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(site.router)
api_router.include_router(recruitment_router, dependencies=[Depends(require_module("recruitment"))])
api_router.include_router(recruitment_setup_router, dependencies=[Depends(require_module("recruitment"))])
api_router.include_router(icici_callback.router, dependencies=_deps(icici_callback))
api_router.include_router(me.router)
api_router.include_router(me_leave.router, dependencies=_deps(me_leave))
api_router.include_router(me_wfh.router, dependencies=_deps(me_wfh))
api_router.include_router(me_regularization.router, dependencies=_deps(me_regularization))
api_router.include_router(me_mobile.router, dependencies=_deps(me_mobile))
api_router.include_router(shifts.me_router, dependencies=_deps(shifts))
api_router.include_router(me_resignation.router, dependencies=_deps(me_resignation))
api_router.include_router(me_bank_change.router, dependencies=_deps(me_bank_change))
api_router.include_router(appointment_letters.me_router, dependencies=_deps(appointment_letters))
api_router.include_router(payslips.me_router, dependencies=_deps(payslips))
api_router.include_router(team_calendar.me_router, dependencies=_deps(team_calendar))
api_router.include_router(salary_advances.me_router, dependencies=_deps(salary_advances))
api_router.include_router(notifications.router)
for module in HR_ROUTERS:
    api_router.include_router(module.router, dependencies=_deps(module, Depends(require_hr)))
