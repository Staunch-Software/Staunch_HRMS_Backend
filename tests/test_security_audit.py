"""Login lockout, password rules, session revocation, security headers and the
HR activity history (audit log)."""
from datetime import date, datetime, timedelta, timezone

import pytest

from app.core import security
from app.core.security import MAX_FAILED_LOGINS, password_problem
from app.models.audit import AuditLog
from app.models.user import AdminUser
from app.services.leave.workflow import apply_leave, hr_approve, manager_decide
from tests.conftest import ADMIN_PASSWORD, ADMIN_USERNAME
from tests.leave_helpers import (
    API,
    PASSWORD,
    bearer,
    credit,
    make_department,
    make_employee,
    make_user,
    seed_types,
    token_for,
)
from tests.test_mobile_attendance import _employee_login, _register
from tests.test_payroll_run_delete import _setup as payroll_setup
from tests.test_payslips import _run


def login(client, username, password):
    return client.post(f"{API}/auth/login", json={"username": username, "password": password},
                       headers={"Authorization": ""})


def actions(db, prefix=""):
    db.expire_all()
    return [a.action for a in db.query(AuditLog).order_by(AuditLog.id) if a.action.startswith(prefix)]


# --- lockout -----------------------------------------------------------------

def test_unknown_user_and_wrong_password_get_the_same_message(client, db_session):
    make_user(db_session, "asha", make_employee(db_session, "E1", "Asha"))
    unknown = login(client, "nobody", "whatever1")
    wrong = login(client, "asha", "whatever1")
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json()["detail"] == wrong.json()["detail"] == "Invalid username or password"
    assert actions(db_session, "auth.login_failed") == ["auth.login_failed"]


def test_five_failures_lock_the_login_and_success_resets_the_counter(client, db_session):
    user = make_user(db_session, "asha", make_employee(db_session, "E1", "Asha"))
    for _ in range(MAX_FAILED_LOGINS - 2):
        assert login(client, "asha", "wrong-pass1").status_code == 401
    assert login(client, "asha", PASSWORD).status_code == 200
    db_session.refresh(user)
    assert user.failed_login_count == 0

    for _ in range(MAX_FAILED_LOGINS - 1):
        assert login(client, "asha", "wrong-pass1").status_code == 401
    locked = login(client, "asha", "wrong-pass1")
    assert locked.status_code == 423
    assert locked.json()["detail"].startswith("Too many failed attempts. Try again in 15 minutes")
    # The right password is refused while locked.
    still = login(client, "asha", PASSWORD)
    assert still.status_code == 423 and "ask HR to unlock" in still.json()["detail"]
    assert "auth.lockout" in actions(db_session)

    rows = {r["employee_code"]: r for r in client.get(f"{API}/employee-logins").json()}
    assert rows["E1"]["locked"] is True

    # The lock expires on its own.
    db_session.refresh(user)
    user.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert login(client, "asha", PASSWORD).status_code == 200


def test_hr_unlock(client, db_session):
    employee = make_employee(db_session, "E1", "Asha")
    make_user(db_session, "asha", employee)
    for _ in range(MAX_FAILED_LOGINS):
        login(client, "asha", "wrong-pass1")
    assert login(client, "asha", PASSWORD).status_code == 423
    response = client.post(f"{API}/employee-logins/{employee.id}/unlock")
    assert response.status_code == 200, response.text
    assert response.json()["locked"] is False
    assert login(client, "asha", PASSWORD).status_code == 200
    assert "employee_login.unlock" in actions(db_session)


def test_hr_password_reset_clears_the_lock_and_signs_out(client, db_session):
    employee = make_employee(db_session, "E1", "Asha")
    make_user(db_session, "asha", employee)
    token = token_for(client, "asha")
    for _ in range(MAX_FAILED_LOGINS):
        login(client, "asha", "wrong-pass1")
    temp = client.post(f"{API}/employee-logins/{employee.id}/reset-password").json()["temporary_password"]
    assert password_problem(temp, "asha") is None
    assert client.get(f"{API}/auth/me", headers=bearer(token)).status_code == 401
    assert login(client, "asha", temp).status_code == 200


# --- password rules -----------------------------------------------------------

@pytest.mark.parametrize("password, ok", [
    ("short1", False),
    ("onlyletters", False),
    ("1234567890", False),
    ("asha2026x", False),       # contains the username
    ("Password123", False),     # common
    ("Welcome1", False),        # common, case-insensitive
    ("Monsoon7Tea", True),
])
def test_password_rules(password, ok):
    assert (password_problem(password, "asha") is None) is ok


def test_change_password_applies_the_rules_and_issues_a_fresh_token(client, db_session):
    make_user(db_session, "asha", make_employee(db_session, "E1", "Asha"))
    token = token_for(client, "asha")

    def change(new, current=PASSWORD, auth=token):
        return client.post(f"{API}/auth/change-password", headers=bearer(auth),
                           json={"current_password": current, "new_password": new})

    assert "letter and one number" in change("abcdefghij").json()["detail"]
    assert "username" in change("Asha12345").json()["detail"]
    assert "common" in change("password123").json()["detail"]
    response = change("Monsoon7Tea")
    assert response.status_code == 200, response.text
    fresh = response.json()["access_token"]

    # The old token is revoked; the new one works.
    assert client.get(f"{API}/auth/me", headers=bearer(token)).status_code == 401
    assert client.get(f"{API}/auth/me", headers=bearer(fresh)).status_code == 200
    user = db_session.query(AdminUser).filter_by(username="asha").one()
    db_session.refresh(user)
    assert user.token_version == 1 and user.password_changed_at is not None
    assert "auth.password_change" in actions(db_session)


def test_password_rules_endpoint(client):
    rules = client.get(f"{API}/auth/password-rules", headers={"Authorization": ""}).json()["rules"]
    assert len(rules) == 4


def test_disabling_a_login_revokes_its_sessions(client, db_session):
    employee = make_employee(db_session, "E1", "Asha")
    make_user(db_session, "asha", employee)
    token = token_for(client, "asha")
    assert client.post(f"{API}/employee-logins/{employee.id}/disable").status_code == 200
    assert client.post(f"{API}/employee-logins/{employee.id}/enable").status_code == 200
    # Re-enabled, but the old session stays revoked.
    assert client.get(f"{API}/auth/me", headers=bearer(token)).status_code == 401
    assert login(client, "asha", PASSWORD).status_code == 200
    assert {"employee_login.disable", "employee_login.enable"} <= set(actions(db_session))


def test_device_token_refused_for_disabled_or_locked_login(client, db_session):
    employee, _, token = _employee_login(client, db_session)
    device_token = _register(client, token).json()["device_token"]
    headers = {"Authorization": "", "X-Device-Token": device_token}
    assert client.get(f"{API}/me/mobile-config", headers=headers).status_code == 200

    user = db_session.query(AdminUser).filter_by(employee_id=employee.id).one()
    user.locked_until = datetime.now(timezone.utc) + timedelta(minutes=5)
    db_session.commit()
    assert client.get(f"{API}/me/mobile-config", headers=headers).status_code == 401

    user.locked_until = None
    db_session.commit()
    assert client.post(f"{API}/employee-logins/{employee.id}/disable").status_code == 200
    assert client.get(f"{API}/me/mobile-config", headers=headers).status_code == 401


# --- security headers ---------------------------------------------------------

def test_security_headers_on_api_and_preflight(client):
    response = client.get("/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "camera=()" in response.headers["permissions-policy"]
    export = client.get(f"{API}/audit-logs/export")
    assert export.status_code == 200
    assert export.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in export.headers["content-disposition"]


# --- audit rows ------------------------------------------------------------------

def test_employee_update_diff_masks_pan_and_reveal_is_logged(client, db_session):
    employee = make_employee(db_session, "E1", "Asha")
    body = {"employee_code": "E1", "first_name": "Asha", "last_name": "Kumar", "pan_number": "ABCDE1234F",
            "basic_salary": 25000}
    assert client.put(f"{API}/employees/{employee.id}", json=body).status_code == 200
    entry = db_session.query(AuditLog).filter_by(action="employee.update").one()
    assert entry.employee_id == employee.id and entry.actor_username == ADMIN_USERNAME
    assert entry.details["pan_number"] == {"from": None, "to": "changed"}
    assert entry.details["last_name"] == {"from": None, "to": "Kumar"}
    assert entry.details["basic_salary"]["to"] == "25000"
    assert "ABCDE1234F" not in str(entry.details) and "ABCDE1234F" not in entry.summary

    # Saving the same values again writes nothing.
    assert client.put(f"{API}/employees/{employee.id}", json=body).status_code == 200
    assert actions(db_session, "employee.update") == ["employee.update"]

    assert client.get(f"{API}/employees/{employee.id}/sensitive").status_code == 200
    reveal = db_session.query(AuditLog).filter_by(action="employee.reveal_sensitive").one()
    assert reveal.details == {"fields": ["PAN"]} and "ABCDE1234F" not in reveal.summary


def test_leave_approval_steps_are_logged(db_session):
    db = db_session
    types = seed_types(db)
    manager = make_employee(db, "M1", "Meena")
    ops = make_department(db, "OPS", manager)
    employee = make_employee(db, "E1", "Asha", manager=manager, department=ops)
    users = {"manager": make_user(db, "mgr", manager), "employee": make_user(db, "emp", employee),
             "hr": make_user(db, "hr2", role="HR")}
    credit(db, employee, types["CL"], 12, 2026)
    application = apply_leave(db, employee=employee, user=users["employee"], leave_type_id=types["CL"].id,
                              from_date=date(2026, 11, 9), from_half="FULL", to_date=date(2026, 11, 10),
                              to_half="FULL", reason="trip", today=date(2026, 11, 2))
    manager_decide(db, application, users["manager"], True, None)
    hr_approve(db, application, users["hr"], "ok")
    db.commit()
    rows = db.query(AuditLog).filter(AuditLog.action.like("leave.%")).order_by(AuditLog.id).all()
    assert [r.action for r in rows] == ["leave.apply", "leave.manager_approve", "leave.approve"]
    approved = rows[-1]
    assert approved.actor_username == "hr2" and approved.employee_id == employee.id
    assert approved.summary.startswith("Approved Casual Leave, 09 Nov 2026 to 10 Nov 2026 (2 days) for Asha")
    assert approved.details["comment"] == "ok"


def test_payroll_run_delete_is_logged(client, db_session):
    employee, schedule = payroll_setup(db_session)
    run = _run(db_session, schedule, employee, date(2026, 9, 30), "Calculated")
    assert client.delete(f"{API}/payroll-runs/{run.id}").status_code == 200
    entry = db_session.query(AuditLog).filter_by(action="payroll_run.delete").one()
    assert entry.entity_id == str(run.id) and "Sep 2026" in entry.summary


def test_settings_change_is_logged(client, db_session):
    current = client.get(f"{API}/settings/approvals").json()
    body = {k: v for k, v in current.items() if k not in ("id", "updated_at", "updated_by")}
    body["payroll_maker_checker"] = not current["payroll_maker_checker"]
    response = client.put(f"{API}/settings/approvals", json=body)
    assert response.status_code == 200, response.text
    entry = db_session.query(AuditLog).filter_by(action="settings.approvals").one()
    assert "payroll_maker_checker" in entry.details


# --- activity history API ----------------------------------------------------------

def test_audit_api_filters_and_export(client, db_session):
    asha = make_employee(db_session, "E1", "Asha")
    ravi = make_employee(db_session, "E2", "Ravi")
    for employee in (asha, ravi):
        client.put(f"{API}/employees/{employee.id}",
                   json={"employee_code": employee.employee_code, "first_name": employee.first_name,
                         "city": "Chennai"})
    login(client, "nobody", "x")

    page = client.get(f"{API}/audit-logs").json()
    assert page["total"] >= 3 and page["items"][0]["created_at"] >= page["items"][-1]["created_at"]

    mine = client.get(f"{API}/audit-logs", params={"employee_id": asha.id}).json()
    assert [i["action"] for i in mine["items"]] == ["employee.update"]
    assert mine["items"][0]["employee_name"] == "Asha" and mine["items"][0]["category"] == "people"

    people = client.get(f"{API}/audit-logs", params={"category": "people"}).json()
    assert {i["action"] for i in people["items"]} == {"employee.update"}
    security_rows = client.get(f"{API}/audit-logs", params={"category": "security"}).json()["items"]
    assert {i["action"] for i in security_rows} == {"auth.login"}

    by_actor = client.get(f"{API}/audit-logs", params={"actor": ADMIN_USERNAME, "action": "employee."}).json()
    assert by_actor["total"] == 2
    text = client.get(f"{API}/audit-logs", params={"q": "ravi"}).json()
    assert text["total"] == 1
    since = (date.today() - timedelta(days=1)).isoformat()
    assert client.get(f"{API}/audit-logs", params={"date_from": "2000-01-01", "date_to": "2000-01-02"}).json()[
        "total"] == 0
    assert client.get(f"{API}/audit-logs", params={"date_from": since}).json()["total"] == page["total"]
    paged = client.get(f"{API}/audit-logs", params={"page": 2, "page_size": 1}).json()
    assert len(paged["items"]) == 1 and paged["page"] == 2

    options = client.get(f"{API}/audit-logs/filters").json()
    assert ADMIN_USERNAME in options["actors"] and "security" in options["categories"]

    export = client.get(f"{API}/audit-logs/export", params={"employee_id": asha.id})
    assert export.status_code == 200
    assert export.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def test_audit_api_is_hr_only(client, db_session):
    make_user(db_session, "asha", make_employee(db_session, "E1", "Asha"))
    token = token_for(client, "asha")
    assert client.get(f"{API}/audit-logs", headers=bearer(token)).status_code == 403
    assert client.get(f"{API}/audit-logs/export", headers=bearer(token)).status_code == 403
    assert client.get(f"{API}/audit-logs", headers={"Authorization": ""}).status_code == 401


def test_admin_fixture_still_logs_in():
    assert password_problem(ADMIN_PASSWORD, ADMIN_USERNAME) is None
    assert security.LOCKOUT_MINUTES == 15
