"""Senior officials exempt from attendance, payroll or approvals: payroll
scope, attendance scope, the no-input warning, requests approved on submit,
the data check and the HR exemptions API."""
from datetime import date, datetime, time
from decimal import Decimal

import pytest

from app.db.seed.pay_groups_seed import seed_pay_groups
from app.models.attendance import AttendanceDaily, AttendanceOverride
from app.models.audit import AuditLog
from app.models.leave import STATUS_APPROVED, LeaveLedger
from app.models.notification import Notification
from app.models.pay_group import EmployeePayProfile, PayGroup
from app.models.pay_schedule import PaySchedule
from app.models.payroll_run import PayrollRun
from app.services.attendance import monthly
from app.services.attendance.regularization import apply_regularization
from app.services.leave.balance import balance
from app.services.leave.wfh import apply_wfh
from app.services.leave.workflow import AUTO_APPROVED_COMMENT, apply_leave, apply_permission
from app.services.payroll_engine.engine import _resolve_employee_scope
from app.services.reports.data_check import data_check
from tests.leave_helpers import credit, make_department, make_employee, make_user, seed_types

SEP1, SEP30 = date(2026, 9, 1), date(2026, 9, 30)


def _cctv(db):
    seed_pay_groups(db)
    return db.query(PayGroup).filter_by(code="CCTV").one()


def _profile(db, employee, group):
    db.add(EmployeePayProfile(employee_id=employee.id, pay_group_id=group.id, daily_wage=1000, skill_level="Skilled",
                              extra={}, effective_from=date(2026, 1, 1)))
    db.commit()


# --- payroll and attendance scope ------------------------------------------------------------

def test_payroll_exempt_left_out_of_pay_group_and_legacy_runs(db_session):
    db = db_session
    cctv = _cctv(db)
    staff = make_employee(db, "E1", joined=date(2025, 1, 1))
    director = make_employee(db, "D1", joined=date(2025, 1, 1))
    director.payroll_exempt = True
    db.commit()
    for person in (staff, director):
        _profile(db, person, cctv)

    group_run = PayrollRun(pay_group_id=cctv.id, period_start=SEP1, period_end=SEP30)
    assert [e.employee_code for e in _resolve_employee_scope(db, group_run)] == ["E1"]
    legacy_run = PayrollRun(pay_group_id=None, period_start=SEP1, period_end=SEP30)
    assert [e.employee_code for e in _resolve_employee_scope(db, legacy_run)] == ["E1"]


def test_attendance_exempt_left_out_of_monthly_processing(db_session):
    db = db_session
    cctv = _cctv(db)
    staff = make_employee(db, "E1", joined=date(2025, 1, 1))
    director = make_employee(db, "D1", joined=date(2025, 1, 1))
    for person in (staff, director):
        _profile(db, person, cctv)
    assert [e.employee_code for e in monthly.group_scope(db, cctv, SEP1, SEP30)] == ["D1", "E1"]
    director.attendance_exempt = True
    db.commit()
    assert [e.employee_code for e in monthly.group_scope(db, cctv, SEP1, SEP30)] == ["E1"]


def test_run_skips_payroll_exempt_and_gives_attendance_exempt_full_pay_without_warning(client, db_session):
    db = db_session
    cctv = _cctv(db)
    staff = make_employee(db, "E1", joined=date(2025, 1, 1))
    officer = make_employee(db, "O1", joined=date(2025, 1, 1))
    director = make_employee(db, "D1", joined=date(2025, 1, 1))
    officer.attendance_exempt = True
    director.payroll_exempt = True
    db.commit()
    for person in (staff, officer, director):
        _profile(db, person, cctv)
    schedule = PaySchedule(schedule_name="Monthly", pay_frequency="Monthly", payment_day_rule={"type": "LastDayOfMonth"},
                           holiday_adjustment="Before", is_active=True, applies_to=None)
    db.add(schedule)
    db.commit()

    run = client.post("/api/v1/payroll-runs", json={
        "pay_schedule_id": schedule.id, "pay_group_id": cctv.id, "period_start": "2026-09-01",
        "period_end": "2026-09-30", "pay_date": "2026-09-30",
    }).json()
    calc = client.post(f"/api/v1/payroll-runs/{run['id']}/calculate")
    assert calc.status_code == 200, calc.text
    items = {i["employee_id"]: i for i in client.get(f"/api/v1/payroll-runs/{run['id']}/line-items").json()}
    assert set(items) == {staff.id, officer.id}

    def warned(item):
        return any("No variable input" in (e.get("warning") or "") for e in item["computation_breakdown"])

    assert warned(items[staff.id])
    assert not warned(items[officer.id])
    assert items[officer.id]["paid_days"] == items[staff.id]["paid_days"]


# --- requests approved on submit ---------------------------------------------------------------

TODAY = date(2026, 11, 2)  # Monday
MON9 = date(2026, 11, 9)


@pytest.fixture()
def org(db_session):
    db = db_session
    types = seed_types(db)
    head = make_employee(db, "M1", "Meena")
    ops = make_department(db, "OPS", head)
    director = make_employee(db, "D1", "Devi", department=ops, joined=date(2025, 1, 1))
    director.approval_exempt = True
    db.commit()
    credit(db, director, types["CL"], 12, 2026)
    users = {"head": make_user(db, "head", head), "director": make_user(db, "dir", director),
             "hr": make_user(db, "hr2", role="HR")}
    return {"db": db, "types": types, "director": director, "users": users}


def test_leave_of_an_approval_exempt_employee_is_approved_and_debited(org):
    db = org["db"]
    application = apply_leave(db, employee=org["director"], user=org["users"]["director"],
                              leave_type_id=org["types"]["CL"].id, from_date=MON9, from_half="FULL", to_date=MON9,
                              to_half="FULL", reason="travel", today=TODAY)
    db.commit()
    assert application.status == STATUS_APPROVED and application.manager_id is None
    assert application.hr_comment == AUTO_APPROVED_COMMENT
    assert balance(db, org["director"].id, org["types"]["CL"].id, 2026) == Decimal("11")
    assert db.query(LeaveLedger).filter_by(employee_id=org["director"].id).count() == 2
    assert db.query(AuditLog).filter_by(action="leave.auto_approve").count() == 1
    hr_notes = db.query(Notification).filter_by(user_id=org["users"]["hr"].id).all()
    assert len(hr_notes) == 1 and "approved automatically" in hr_notes[0].title
    assert db.query(Notification).filter_by(user_id=org["users"]["head"].id).count() == 0


def test_permission_and_wfh_of_an_approval_exempt_employee_are_approved(org):
    db = org["db"]
    permission = apply_permission(db, employee=org["director"], user=org["users"]["director"], day=date(2026, 11, 3),
                                  from_time=time(9, 30), to_time=time(10, 30), reason="errand", today=TODAY)
    wfh = apply_wfh(db, employee=org["director"], user=org["users"]["director"], from_date=MON9, to_date=MON9,
                    half=None, reason="home", today=TODAY)
    assert permission.status == STATUS_APPROVED and wfh.status == STATUS_APPROVED


def test_missed_punch_of_an_approval_exempt_employee_is_applied_at_once(org):
    db = org["db"]
    day = date(2026, 11, 19)
    director = org["director"]
    db.add(AttendanceDaily(employee_code=director.employee_code, employee_id=director.id, work_date=day,
                           punch_in=datetime(2026, 11, 19, 9, 25), punch_out=None, punch_count=1))
    db.commit()
    request = apply_regularization(db, employee=director, user=org["users"]["director"], day=day, punch_in=None,
                                   punch_out=time(18, 30), reason_code="DEVICE_NOT_WORKING", reason=None,
                                   today=date(2026, 11, 20))
    db.commit()
    assert request.status == STATUS_APPROVED and request.applied_sides == "OUT"
    row = db.query(AttendanceOverride).filter_by(employee_id=director.id, work_date=day, is_active=True).one()
    assert row.punch_out == datetime(2026, 11, 19, 18, 30)


# --- data check ----------------------------------------------------------------------------

def test_data_check_skips_payroll_and_approval_issues_for_exempt_employees(db_session):
    db = db_session
    ops = make_department(db, "OPS")
    make_employee(db, "E1", joined=date(2025, 1, 1), department=ops)
    director = make_employee(db, "D1", joined=date(2025, 1, 1), department=ops)
    director.payroll_exempt = True
    director.approval_exempt = True
    db.commit()
    rows = {r["employee_code"]: {i["code"] for i in r["issues"]} for r in data_check(db)["employees"]}
    assert {"no_pay_group", "no_bank_account", "no_pan", "department_no_manager"} <= rows["E1"]
    assert not rows.get("D1", set()) & {"no_pay_group", "no_bank_account", "no_pan", "department_no_manager"}


# --- HR API -------------------------------------------------------------------------------

def test_exemptions_api_sets_lists_and_audits(client, db_session):
    db = db_session
    director = make_employee(db, "D1", "Devi")
    make_employee(db, "E1", "Asha")
    assert client.get("/api/v1/employee-exemptions").json() == []

    resp = client.put(f"/api/v1/employee-exemptions/{director.id}",
                      json={"attendance_exempt": True, "payroll_exempt": True})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["attendance_exempt"], body["payroll_exempt"], body["approval_exempt"]) == (True, True, False)

    listed = client.get("/api/v1/employee-exemptions").json()
    assert [r["employee_code"] for r in listed] == ["D1"]
    employee = client.get(f"/api/v1/employees/{director.id}").json()
    assert employee["payroll_exempt"] is True and employee["approval_exempt"] is False

    entry = db.query(AuditLog).filter_by(action="employee.exemptions").one()
    assert entry.employee_id == director.id and "attendance, payroll" in entry.summary

    client.put(f"/api/v1/employee-exemptions/{director.id}", json={"approval_exempt": True})
    db.refresh(director)
    assert director.attendance_exempt and director.payroll_exempt and director.approval_exempt
    assert client.put("/api/v1/employee-exemptions/9999", json={"payroll_exempt": True}).status_code == 404


def test_salary_advance_refused_for_payroll_exempt(client, db_session):
    director = make_employee(db_session, "D1", "Devi")
    director.payroll_exempt = True
    db_session.commit()
    resp = client.post("/api/v1/salary-advances", json={
        "employee_id": director.id, "amount": 10000, "given_on": "2026-11-01", "recovery_start": "2026-12",
        "installments": 2,
    })
    assert resp.status_code == 400 and "exempt from payroll" in resp.json()["detail"]
