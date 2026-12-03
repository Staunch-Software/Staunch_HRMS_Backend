"""Salary advances: ADVANCE_RECOVERY in pay-group runs (CCTV group, see
test_pay_group_run for E-R1/E-R2 figures: E-R1 net ROUNDUP(26676.34) = 26677,
E-R2 net 29416), PROVISIONAL -> FINAL on approve, removed on recalc /
cancel / delete, auto-close, skip month, net-pay cap, portal view."""
from datetime import date

from app.core.security import hash_password
from app.db.seed.pay_groups_seed import seed_pay_groups
from app.models.employee import Employee
from app.models.pay_group import PayGroup
from app.models.pay_schedule import PaySchedule
from app.models.salary_advance import AdvanceRecovery, SalaryAdvance
from app.models.user import ROLE_EMPLOYEE, AdminUser
from app.models.variable_pay import VariablePayInput


def _employee(db, code):
    employee = Employee(employee_code=code, first_name=code, status="Active", date_of_joining=date(2025, 1, 1))
    db.add(employee)
    db.commit()
    db.refresh(employee)
    return employee


def _setup(client, db):
    seed_pay_groups(db)
    cctv = db.query(PayGroup).filter(PayGroup.code == "CCTV").one()
    r1, r2 = _employee(db, "E-R1"), _employee(db, "E-R2")
    for employee in (r1, r2):
        resp = client.put(f"/api/v1/employees/{employee.id}/pay-profile", json={
            "pay_group_id": cctv.id, "daily_wage": 1000, "skill_level": "Skilled", "effective_from": "2026-01-01"})
        assert resp.status_code == 200, resp.text
    db.add(VariablePayInput(employee_id=r1.id, period_start=date(2026, 9, 1), period_end=date(2026, 9, 30),
                            present_days=24, lop_days=2, overtime_hours=0,
                            ad_hoc_earnings=[], ad_hoc_deductions=[{"component_code": "LOAN", "amount": 500}]))
    schedule = PaySchedule(schedule_name="Monthly", pay_frequency="Monthly", payment_day_rule={"type": "LastDayOfMonth"},
                           holiday_adjustment="Before", is_active=True, applies_to=None)
    db.add(schedule)
    db.commit()
    return cctv, schedule, r1, r2


def _run(client, cctv, schedule, month="09", last="30"):
    resp = client.post("/api/v1/payroll-runs", json={
        "pay_schedule_id": schedule.id, "pay_group_id": cctv.id, "period_start": f"2026-{month}-01",
        "period_end": f"2026-{month}-{last}", "pay_date": f"2026-{month}-{last}"})
    assert resp.status_code == 201, resp.text
    run_id = resp.json()["id"]
    calc = client.post(f"/api/v1/payroll-runs/{run_id}/calculate")
    assert calc.status_code == 200 and calc.json()["status"] == "Calculated", calc.text
    return run_id


def _items(client, run_id):
    return {i["employee_id"]: i for i in client.get(f"/api/v1/payroll-runs/{run_id}/line-items").json()}


def _advance(client, employee, **body):
    payload = {"employee_id": employee.id, "amount": 5000, "given_on": "2026-08-20", "reason": "Medical",
               "recovery_start": "2026-09", "installment_amount": 2000, **body}
    resp = client.post("/api/v1/salary-advances", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _recovery_line(item):
    return next((b for b in item["computation_breakdown"] if b["component_code"] == "ADVANCE_RECOVERY"), None)


def test_recovery_deducted_and_finalised_on_approve(client, db_session):
    cctv, schedule, r1, r2 = _setup(client, db_session)
    advance = _advance(client, r1)
    run_id = _run(client, cctv, schedule)

    items = _items(client, run_id)
    one, two = items[r1.id], items[r2.id]
    line = _recovery_line(one)
    assert line["component_name"] == "Salary advance recovery" and line["resolved_amount"] == 2000
    assert one["net_pay"] == 24677 and one["total_deductions"] == 5380
    assert two["net_pay"] == 29416 and _recovery_line(two) is None

    detail = client.get(f"/api/v1/salary-advances/{advance['id']}").json()
    assert [(r["month"], r["amount"], r["status"]) for r in detail["recoveries"]] == [("2026-09", 2000, "PROVISIONAL")]
    assert detail["outstanding"] == 3000 and detail["next_recovery_month"] == "2026-10"
    assert [(s["month"], s["amount"]) for s in detail["schedule"]] == [("2026-10", 2000), ("2026-11", 1000)]

    assert client.post(f"/api/v1/payroll-runs/{run_id}/calculate").status_code == 200
    assert db_session.query(AdvanceRecovery).count() == 1

    assert client.post(f"/api/v1/payroll-runs/{run_id}/approve", json={}).status_code == 200
    detail = client.get(f"/api/v1/salary-advances/{advance['id']}").json()
    assert detail["recoveries"][0]["status"] == "FINAL" and detail["recoveries"][0]["payroll_run_id"] == run_id
    assert detail["status"] == "ACTIVE" and detail["recovered_final"] == 2000


def test_delete_and_cancel_remove_recoveries(client, db_session):
    cctv, schedule, r1, _ = _setup(client, db_session)
    advance = _advance(client, r1)
    run_id = _run(client, cctv, schedule)
    assert db_session.query(AdvanceRecovery).count() == 1
    assert client.delete(f"/api/v1/payroll-runs/{run_id}").status_code == 200
    assert db_session.query(AdvanceRecovery).count() == 0

    run_id = _run(client, cctv, schedule)
    assert db_session.query(AdvanceRecovery).count() == 1
    assert client.post(f"/api/v1/payroll-runs/{run_id}/cancel").status_code == 200
    assert db_session.query(AdvanceRecovery).count() == 0
    assert client.get(f"/api/v1/salary-advances/{advance['id']}").json()["outstanding"] == 5000


def test_auto_close_and_reopen(client, db_session):
    cctv, schedule, r1, _ = _setup(client, db_session)
    advance = _advance(client, r1, amount=1500, installment_amount=None, installments=1)
    assert advance["installment_amount"] == 1500
    run_id = _run(client, cctv, schedule)
    assert _recovery_line(_items(client, run_id)[r1.id])["resolved_amount"] == 1500
    assert client.post(f"/api/v1/payroll-runs/{run_id}/approve", json={}).status_code == 200
    detail = client.get(f"/api/v1/salary-advances/{advance['id']}").json()
    assert detail["status"] == "CLOSED" and detail["outstanding"] == 0

    assert client.delete(f"/api/v1/payroll-runs/{run_id}").status_code == 200
    detail = client.get(f"/api/v1/salary-advances/{advance['id']}").json()
    assert detail["status"] == "ACTIVE" and detail["outstanding"] == 1500


def test_skip_month_and_installment_change(client, db_session):
    cctv, schedule, r1, _ = _setup(client, db_session)
    advance = _advance(client, r1)
    skipped = client.post(f"/api/v1/salary-advances/{advance['id']}/skip-month", json={"month": "2026-09"})
    assert skipped.status_code == 200 and skipped.json()["skip_months"] == ["2026-09"]
    assert skipped.json()["schedule"][0] == {"month": "2026-09", "amount": 0.0, "skipped": True}
    run_id = _run(client, cctv, schedule)
    assert _recovery_line(_items(client, run_id)[r1.id]) is None
    assert _items(client, run_id)[r1.id]["net_pay"] == 26677

    client.post(f"/api/v1/salary-advances/{advance['id']}/skip-month", json={"month": "2026-09", "skip": False})
    edit = client.put(f"/api/v1/salary-advances/{advance['id']}", json={"installment_amount": 1000})
    assert edit.status_code == 200 and edit.json()["installment_amount"] == 1000
    client.post(f"/api/v1/payroll-runs/{run_id}/calculate")
    assert _recovery_line(_items(client, run_id)[r1.id])["resolved_amount"] == 1000


def test_recovery_capped_at_net_pay(client, db_session):
    cctv, schedule, r1, _ = _setup(client, db_session)
    _advance(client, r1, amount=100000, installment_amount=50000)
    run_id = _run(client, cctv, schedule)
    one = _items(client, run_id)[r1.id]
    assert _recovery_line(one)["resolved_amount"] == 26676.34
    assert one["net_pay"] == 0
    assert any("net pay limit" in (b.get("warning") or "") for b in one["computation_breakdown"])


def test_close_cancel_and_validation(client, db_session):
    _, _, r1, r2 = _setup(client, db_session)
    bad = client.post("/api/v1/salary-advances", json={
        "employee_id": r1.id, "amount": 1000, "given_on": "2026-08-01", "recovery_start": "2026-9",
        "installment_amount": 500})
    assert bad.status_code == 400
    both = client.post("/api/v1/salary-advances", json={
        "employee_id": r1.id, "amount": 1000, "given_on": "2026-08-01", "recovery_start": "2026-09"})
    assert both.status_code == 400

    a = _advance(client, r1)
    cancelled = client.post(f"/api/v1/salary-advances/{a['id']}/cancel", json={"note": "entered twice"})
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "CANCELLED"

    b = _advance(client, r2, installments=4, installment_amount=None)
    assert b["installment_amount"] == 1250
    closed = client.post(f"/api/v1/salary-advances/{b['id']}/close", json={"note": "Repaid in cash"})
    assert closed.status_code == 200
    body = closed.json()
    assert body["status"] == "CLOSED" and body["outstanding"] == 0
    assert body["recoveries"][0]["amount"] == 5000 and body["recoveries"][0]["status"] == "FINAL"
    assert {r["action"] for r in _audit(db_session)} >= {"salary_advance.create", "salary_advance.cancel",
                                                        "salary_advance.close"}
    assert len(client.get("/api/v1/salary-advances?status=ACTIVE").json()) == 0


def _audit(db):
    from app.models.audit import AuditLog
    return [{"action": a.action} for a in db.query(AuditLog).all()]


def test_portal_sees_own_advances_and_hr_only(client, db_session):
    _, _, r1, r2 = _setup(client, db_session)
    _advance(client, r1)
    _advance(client, r2, amount=800, installment_amount=800)
    db_session.add(AdminUser(username="emp1", hashed_password=hash_password("Emp12345!"), role=ROLE_EMPLOYEE,
                             employee_id=r1.id, is_active=True, must_change_password=False))
    db_session.commit()
    token = client.post("/api/v1/auth/login", json={"username": "emp1", "password": "Emp12345!"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    mine = client.get("/api/v1/me/salary-advances", headers=headers)
    assert mine.status_code == 200
    assert [(a["amount"], a["outstanding"]) for a in mine.json()] == [(5000, 5000)]
    assert client.get("/api/v1/salary-advances", headers=headers).status_code == 403
    assert db_session.query(SalaryAdvance).count() == 2
