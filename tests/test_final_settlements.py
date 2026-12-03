"""Full and final settlement: component math, the API lifecycle, maker-checker,
approval side effects, statement PDF/Excel and HR-only access.

Base case (no pay profile, monthly overrides basic+DA 26000, gross 39000):
  DOJ 2020-01-01, resigned 2026-09-11, LWD 2026-09-30, notice 30 days
  EL balance 12       -> 12 x (26000 / 26 = 1000) = 12000
  service 6y 9m       -> gratuity 15/26 x 26000 x 7 = 105000
  served 20 of 30     -> notice recovery 10 x 39000 / 30 = 13000
  advance outstanding -> 5000
  net = 12000 + 105000 - 13000 - 5000 = 99000
"""
from datetime import date
from decimal import Decimal

from app.core.security import hash_password
from app.db.seed.pay_groups_seed import seed_pay_groups
from app.models.employee import Employee
from app.models.leave import ENTRY_CREDIT, LeaveLedger, LeaveType
from app.models.pay_group import PayGroup
from app.models.pay_schedule import PaySchedule
from app.models.salary_advance import SalaryAdvance
from app.models.user import ROLE_EMPLOYEE, ROLE_HR, AdminUser
from app.services.approval_settings import update_settings as update_approval_settings
from app.services.final_settlement.calculate import gratuity, notice_recovery, service_parts
from app.services.leave.balance import balance, leave_year_for

URL = "/api/v1/final-settlements"


# --- pure math ----------------------------------------------------------------

def test_service_parts():
    assert service_parts(date(2020, 1, 1), date(2024, 12, 31)) == (5, 0, 0)
    assert service_parts(date(2020, 1, 15), date(2024, 9, 14)) == (4, 8, 0)
    assert service_parts(date(2020, 1, 1), date(2026, 9, 30)) == (6, 9, 0)
    assert service_parts(date(2026, 3, 31), date(2026, 4, 29)) == (0, 0, 30)


def test_gratuity_eligibility_rounding_and_cap():
    amount, basis, years = gratuity(Decimal(26000), 4, 8, Decimal(2000000))
    assert amount == 0 and years == 0 and basis.startswith("Not eligible (4y 8m")
    amount, _, years = gratuity(Decimal(26000), 5, 5, None)
    assert (amount, years) == (Decimal("75000.00"), 5)
    amount, basis, years = gratuity(Decimal(26000), 5, 6, None)
    assert (amount, years) == (Decimal("90000.00"), 6) and "6 months count as a year" in basis
    amount, basis, years = gratuity(Decimal(500000), 30, 0, Decimal(2000000))
    assert amount == Decimal("2000000.00") and "capped" in basis


def test_notice_recovery_shortfall_and_waiver():
    assert notice_recovery(30, 30, Decimal(39000), False, None)[0] == 0
    amount, basis, short = notice_recovery(30, 20, Decimal(39000), False, None)
    assert (amount, short) == (Decimal("13000.00"), 10) and "10 days short" in basis
    amount, basis, short = notice_recovery(30, 20, Decimal(39000), True, "Mutual agreement")
    assert amount == 0 and short == 10 and basis.startswith("Waived: Mutual agreement")


# --- API ----------------------------------------------------------------------

def _employee(db, code="FS-1", joined=date(2020, 1, 1), **extra):
    employee = Employee(employee_code=code, first_name=code, status="Active", date_of_joining=joined, **extra)
    db.add(employee)
    db.commit()
    db.refresh(employee)
    return employee


def _el(db, employee, days=12, on=date(2026, 9, 30)):
    leave_type = db.query(LeaveType).filter(LeaveType.code == "EL").first()
    if leave_type is None:
        leave_type = LeaveType(code="EL", name="Earned Leave", annual_entitlement=Decimal(15))
        db.add(leave_type)
        db.flush()
    db.add(LeaveLedger(employee_id=employee.id, leave_type_id=leave_type.id, leave_year=leave_year_for(db, on),
                       entry_type=ENTRY_CREDIT, days=Decimal(days)))
    db.commit()
    return leave_type


def _advance(client, employee, amount=5000):
    resp = client.post("/api/v1/salary-advances", json={
        "employee_id": employee.id, "amount": amount, "given_on": "2026-05-01", "recovery_start": "2026-12",
        "installment_amount": 1000})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _body(employee, **extra):
    return {"employee_id": employee.id, "resignation_date": "2026-09-11", "last_working_day": "2026-09-30",
            "notice_period_days": 30, "monthly_basic_da_override": 26000, "monthly_gross_override": 39000, **extra}


def _lines(body):
    return {ln["code"]: ln for ln in body["lines"]}


def test_settlement_components(client, db_session):
    employee = _employee(db_session)
    _el(db_session, employee)
    _advance(client, employee)

    resp = client.post(f"{URL}/preview", json=_body(employee))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    lines = _lines(body)
    assert body["id"] is None and body["service"]["label"] == "6y 9m"
    assert lines["LEAVE_ENC_EL"]["amount"] == 12000
    assert lines["LEAVE_ENC_EL"]["basis"].startswith("12 days × ₹1,000.00")
    assert lines["GRATUITY"]["amount"] == 105000
    assert lines["NOTICE_RECOVERY"]["amount"] == 13000
    assert (body["notice_served_days"], body["notice_shortfall_days"]) == (20, 10)
    assert lines["ADVANCE_RECOVERY"]["amount"] == 5000
    assert (body["total_earnings"], body["total_deductions"], body["net_payable"]) == (117000, 18000, 99000)
    assert "FINAL_MONTH_PAY" not in lines
    assert any("No pay group profile" in w for w in body["warnings"])
    assert client.get(URL).json() == []

    client.put("/api/v1/final-settlement-settings", json={"encashment_basis": "GROSS_30"})
    body = client.post(f"{URL}/preview", json=_body(employee, notice_recovery_waived=True,
                                                     waiver_reason="Garden leave")).json()
    lines = _lines(body)
    assert lines["LEAVE_ENC_EL"]["amount"] == 15600
    assert lines["NOTICE_RECOVERY"]["amount"] == 0 and lines["NOTICE_RECOVERY"]["basis"].startswith("Waived")


def test_not_eligible_gratuity_and_negative_net(client, db_session):
    employee = _employee(db_session, joined=date(2022, 1, 15))
    _advance(client, employee)
    body = client.post(f"{URL}/preview", json=_body(employee, resignation_date="2026-09-30")).json()
    lines = _lines(body)
    assert lines["GRATUITY"]["amount"] == 0 and lines["GRATUITY"]["basis"].startswith("Not eligible (4y 8m")
    assert lines["NOTICE_RECOVERY"]["amount"] == 37700
    assert body["net_payable"] == -42700
    assert body["net_in_words"].startswith("Minus Rupees Forty Two Thousand Seven Hundred")


def _cctv_setup(client, db, employee):
    seed_pay_groups(db)
    cctv = db.query(PayGroup).filter(PayGroup.code == "CCTV").one()
    resp = client.put(f"/api/v1/employees/{employee.id}/pay-profile", json={
        "pay_group_id": cctv.id, "daily_wage": 1000, "skill_level": "Skilled", "effective_from": "2026-01-01"})
    assert resp.status_code == 200, resp.text
    return cctv


def test_final_month_pro_rata_through_pay_group(client, db_session):
    employee = _employee(db_session)
    cctv = _cctv_setup(client, db_session, employee)
    body = client.post(f"{URL}/preview", json={
        "employee_id": employee.id, "resignation_date": "2026-08-16", "last_working_day": "2026-09-15",
        "notice_period_days": 30, "lop_days": 1}).json()
    lines = _lines(body)
    assert body["basis"]["monthly_basic_da"] == 26000
    assert body["basis"]["pay_group_code"] == "CCTV"
    final = lines["FINAL_MONTH_PAY"]
    assert final["label"] == "Salary for 1–15 Sep 2026"
    assert "15 days" in final["basis"] and "less 1 LOP day" in final["basis"] and "14 payable days" in final["basis"]
    full = client.post(f"{URL}/preview", json={
        "employee_id": employee.id, "resignation_date": "2026-08-31", "last_working_day": "2026-09-30",
        "notice_period_days": 30}).json()
    full_month = _lines(full)["FINAL_MONTH_PAY"]["amount"]
    assert 0 < final["amount"] < full_month / 2
    assert any(code.startswith("FM_PF") for code in lines)
    assert lines["NOTICE_RECOVERY"]["amount"] == 0

    schedule = PaySchedule(schedule_name="Monthly", pay_frequency="Monthly", payment_day_rule={"type": "LastDayOfMonth"},
                           holiday_adjustment="Before", is_active=True, applies_to=None)
    db_session.add(schedule)
    db_session.commit()
    run = client.post("/api/v1/payroll-runs", json={
        "pay_schedule_id": schedule.id, "pay_group_id": cctv.id, "period_start": "2026-09-01",
        "period_end": "2026-09-30", "pay_date": "2026-09-30"}).json()
    client.post(f"/api/v1/payroll-runs/{run['id']}/calculate")
    covered = client.post(f"{URL}/preview", json={"employee_id": employee.id, "last_working_day": "2026-09-15",
                                                   "resignation_date": "2026-08-16"}).json()
    assert "FINAL_MONTH_PAY" not in _lines(covered)
    assert any(f"Payroll run #{run['id']}" in w for w in covered["warnings"])


def test_lifecycle_approval_side_effects_and_statement(client, db_session):
    employee = _employee(db_session)
    leave_type = _el(db_session, employee)
    advance = _advance(client, employee)
    db_session.add(AdminUser(username="fs1", hashed_password=hash_password("Emp12345!"), role=ROLE_EMPLOYEE,
                             employee_id=employee.id, is_active=True))
    db_session.commit()

    created = client.post(URL, json=_body(employee))
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert created.json()["status"] == "DRAFT" and created.json()["calculated_by"] == "admin"
    assert client.post(URL, json=_body(employee)).status_code == 409

    added = client.post(f"{URL}/{sid}/manual-lines", json={"label": "Asset recovery", "type": "DEDUCTION",
                                                          "amount": 2500, "notes": "Laptop charger"})
    assert added.status_code == 200 and added.json()["net_payable"] == 96500
    line_id = next(ln["id"] for ln in added.json()["lines"] if ln["manual"])
    bonus = client.post(f"{URL}/{sid}/manual-lines", json={"label": "Bonus", "type": "EARNING", "amount": 1000})
    assert bonus.json()["net_payable"] == 97500
    recalc = client.post(f"{URL}/{sid}/recalculate")
    assert recalc.json()["net_payable"] == 97500
    removed = client.delete(f"{URL}/{sid}/manual-lines/{line_id}")
    assert removed.json()["net_payable"] == 100000

    assert client.post(f"{URL}/{sid}/mark-paid", json={"paid_on": "2026-10-05"}).status_code == 400
    approved = client.post(f"{URL}/{sid}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED" and approved.json()["approved_by"] == "admin"

    db_session.expire_all()
    employee = db_session.get(Employee, employee.id)
    assert employee.status == "Inactive" and employee.date_of_leaving == date(2026, 9, 30)
    assert db_session.query(AdminUser).filter(AdminUser.username == "fs1").one().is_active is False
    adv = db_session.get(SalaryAdvance, advance["id"])
    assert adv.status == "CLOSED"
    assert [(r.settlement_id, float(r.amount), r.status) for r in adv.recoveries] == [(sid, 5000.0, "FINAL")]
    assert balance(db_session, employee.id, leave_type.id, leave_year_for(db_session, date(2026, 9, 30))) == 0

    assert client.post(f"{URL}/{sid}/cancel", json={}).status_code == 400
    paid = client.post(f"{URL}/{sid}/mark-paid", json={"paid_on": "2026-10-05", "payment_reference": "UTR123"})
    assert paid.status_code == 200 and paid.json()["status"] == "PAID" and paid.json()["payment_reference"] == "UTR123"
    assert [r["status"] for r in client.get(f"{URL}?status=PAID").json()] == ["PAID"]

    pdf = client.get(f"{URL}/{sid}/statement.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    xlsx = client.get(f"{URL}/{sid}/statement.xlsx")
    assert xlsx.status_code == 200 and xlsx.content.startswith(b"PK")

    from app.models.audit import AuditLog
    actions = {a.action for a in db_session.query(AuditLog).all()}
    assert {"final_settlement.create", "final_settlement.recalculate", "final_settlement.approve",
            "final_settlement.pay", "salary_advance.close"} <= actions


def test_advance_change_blocks_approval_and_cancel(client, db_session):
    employee = _employee(db_session)
    sid = client.post(URL, json=_body(employee)).json()["id"]
    _advance(client, employee, amount=1700)
    blocked = client.post(f"{URL}/{sid}/approve")
    assert blocked.status_code == 409 and "recalculate" in blocked.json()["detail"]
    assert db_session.get(Employee, employee.id).status == "Active"
    cancelled = client.post(f"{URL}/{sid}/cancel", json={"reason": "Withdrew resignation"})
    assert cancelled.json()["status"] == "CANCELLED"
    assert client.post(URL, json=_body(employee)).status_code == 201


def _login(client, username, password):
    token = client.post("/api/v1/auth/login", json={"username": username, "password": password}).json()
    return {"Authorization": f"Bearer {token['access_token']}"}


def test_maker_checker(client, db_session):
    update_approval_settings(db_session, {"payroll_maker_checker": True})
    db_session.add(AdminUser(username="checker", hashed_password=hash_password("Check1234!"), role=ROLE_HR,
                             is_active=True))
    db_session.commit()
    employee = _employee(db_session)
    sid = client.post(URL, json=_body(employee)).json()["id"]
    assert client.get(f"{URL}/{sid}").json()["maker_checker"] is True
    assert client.post(f"{URL}/{sid}/approve").status_code == 400
    assert client.post(f"{URL}/{sid}/submit").json()["status"] == "PENDING_APPROVAL"
    own = client.post(f"{URL}/{sid}/approve")
    assert own.status_code == 403
    other = client.post(f"{URL}/{sid}/approve", headers=_login(client, "checker", "Check1234!"))
    assert other.status_code == 200 and other.json()["approved_by"] == "checker"


def test_hr_only(client, db_session):
    employee = _employee(db_session)
    db_session.add(AdminUser(username="emp2", hashed_password=hash_password("Emp12345!"), role=ROLE_EMPLOYEE,
                             employee_id=employee.id, is_active=True))
    db_session.commit()
    headers = _login(client, "emp2", "Emp12345!")
    assert client.get(URL, headers=headers).status_code == 403
    assert client.post(f"{URL}/preview", json=_body(employee), headers=headers).status_code == 403
    assert client.get("/api/v1/final-settlement-settings", headers=headers).status_code == 403
    settings = client.get("/api/v1/final-settlement-settings").json()
    assert settings["encashable_leave_codes"] == ["EL"] and settings["default_notice_days"] == 30
    assert settings["gratuity_cap"] == 2000000
