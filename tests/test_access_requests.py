"""Email OTP sign-in, access requests and HR approval.

Email delivery and Microsoft token validation are mocked: nothing is sent.
"""
from datetime import datetime, timedelta, timezone

import pytest

import app.api.v1.auth as auth_api
import app.services.email_otp as otp_service
from app.core.security import hash_password
from app.models.access_request import AccessRequest
from app.models.email_otp import EmailOtp
from app.models.employee import Employee
from app.models.user import ROLE_EMPLOYEE, AdminUser
from tests.sign_in_helpers import enable_sign_in


@pytest.fixture(autouse=True)
def _sign_in_on(db_session):
    enable_sign_in(db_session)


API = "/api/v1"
EMAIL = "asha.personal@gmail.com"
TENANT = "11111111-1111-1111-1111-111111111111"
OID = "55555555-5555-5555-5555-555555555555"
NO_AUTH = {"Authorization": ""}


class Mailbox:
    def __init__(self):
        self.codes = []

    def last(self):
        return self.codes[-1]


@pytest.fixture()
def mailbox(monkeypatch):
    box = Mailbox()

    def fake_deliver(db, cfg, message):
        box.codes.append(message.html.split("code is ")[1].split(".")[0])

    monkeypatch.setattr(otp_service, "can_send", lambda cfg: True)
    monkeypatch.setattr(otp_service, "deliver", fake_deliver)
    monkeypatch.setattr(otp_service.settings, "EMAIL_OTP_RESEND_SECONDS", 0)
    return box


def make_employee(db, code="EMP1", personal=EMAIL, work=None, status="Active", login=True):
    employee = Employee(employee_code=code, first_name="Asha", last_name="K",
                        personal_email=personal, work_email=work, status=status)
    db.add(employee)
    db.flush()
    if login:
        db.add(AdminUser(username=code, hashed_password=hash_password("Temp1234x"), role=ROLE_EMPLOYEE,
                         employee_id=employee.id, must_change_password=True))
    db.commit()
    return employee


def request_code(client, email=EMAIL):
    return client.post(f"{API}/auth/email-otp/request", json={"email": email}, headers=NO_AUTH)


def verify(client, otp, email=EMAIL):
    return client.post(f"{API}/auth/email-otp/verify", json={"email": email, "otp": otp}, headers=NO_AUTH)


def sign_in(client, mailbox, email=EMAIL):
    request_code(client, email)
    return verify(client, mailbox.last(), email)


def only_request(db):
    db.expire_all()
    return db.query(AccessRequest).one()


def test_request_is_generic_and_stores_only_hash(client, db_session, mailbox):
    make_employee(db_session)
    known = request_code(client)
    unknown = request_code(client, "nobody@yahoo.com")
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()

    otp = mailbox.codes[0]
    assert len(otp) == 6 and otp.isdigit()
    row = db_session.query(EmailOtp).filter_by(email=EMAIL).one()
    assert otp not in (row.otp_hash, row.email) and len(row.otp_hash) == 64


def test_invalid_email_sends_nothing_but_looks_the_same(client, mailbox):
    response = request_code(client, "not-an-email")
    assert response.status_code == 200
    assert mailbox.codes == []


def test_unapproved_employee_creates_pending_request(client, db_session, mailbox):
    employee = make_employee(db_session)
    response = sign_in(client, mailbox)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending" and body["access_token"] is None
    access = only_request(db_session)
    assert (access.status, access.employee_id, access.auth_method) == ("PENDING", employee.id, "EMAIL_OTP")


def test_unknown_email_needs_hr_review_and_no_account_is_created(client, db_session, mailbox):
    response = sign_in(client, mailbox, "stranger@gmail.com")
    assert response.json()["status"] == "pending"
    access = only_request(db_session)
    assert access.employee_id is None
    assert db_session.query(Employee).count() == 0
    assert db_session.query(AdminUser).count() == 1  # only the seeded HR admin


def test_otp_is_single_use(client, db_session, mailbox):
    make_employee(db_session)
    request_code(client)
    otp = mailbox.last()
    assert verify(client, otp).status_code == 200
    assert verify(client, otp).status_code == 400


def test_wrong_code_attempts_are_limited(client, db_session, mailbox):
    make_employee(db_session)
    request_code(client)
    real = mailbox.last()
    wrong = "000000" if real != "000000" else "111111"
    for _ in range(5):
        assert verify(client, wrong).status_code == 400
    assert verify(client, real).status_code == 400  # locked even for the right code


def test_expired_code_is_rejected(client, db_session, mailbox):
    make_employee(db_session)
    request_code(client)
    row = db_session.query(EmailOtp).one()
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert verify(client, mailbox.last()).status_code == 400


def test_new_code_invalidates_previous(client, db_session, mailbox):
    make_employee(db_session)
    request_code(client)
    first = mailbox.last()
    request_code(client)
    second = mailbox.last()
    if first != second:
        assert verify(client, first).status_code == 400
    assert verify(client, second).status_code == 200


def test_resend_cooldown_and_email_rate_limit(client, db_session, mailbox, monkeypatch):
    monkeypatch.setattr(otp_service.settings, "EMAIL_OTP_RESEND_SECONDS", 60)
    request_code(client)
    assert request_code(client).status_code == 200  # generic, but nothing new is sent
    assert len(mailbox.codes) == 1

    monkeypatch.setattr(otp_service.settings, "EMAIL_OTP_RESEND_SECONDS", 0)
    for _ in range(10):
        request_code(client)
    assert len(mailbox.codes) == 5  # EMAIL_OTP_EMAIL_LIMIT_PER_HOUR


def test_ip_rate_limit(client, mailbox, monkeypatch):
    monkeypatch.setattr(otp_service.settings, "EMAIL_OTP_IP_LIMIT_PER_HOUR", 2)
    for index in range(5):
        request_code(client, f"person{index}@gmail.com")
    assert len(mailbox.codes) == 2


def approve(client, access_id, **body):
    return client.post(f"{API}/access-requests/{access_id}/approve", json=body)


def test_approved_employee_gets_token_and_portal_access(client, db_session, mailbox):
    make_employee(db_session)
    sign_in(client, mailbox)
    access = only_request(db_session)
    assert approve(client, access.id).status_code == 200

    response = sign_in(client, mailbox)
    body = response.json()
    assert body["status"] == "approved" and body["role"] == ROLE_EMPLOYEE
    me = client.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200 and me.json()["auth_method"] == "email_otp"
    # Email OTP satisfies the first-login password change for portal calls.
    profile = client.get(f"{API}/me/profile", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert profile.status_code == 200


def test_reject_requires_reason_and_blocks_login(client, db_session, mailbox):
    make_employee(db_session)
    sign_in(client, mailbox)
    access = only_request(db_session)
    url = f"{API}/access-requests/{access.id}/reject"
    assert client.post(url, json={"reason": "  "}).status_code == 400
    assert client.post(url, json={"reason": "Not a current employee"}).status_code == 200

    body = sign_in(client, mailbox).json()
    assert body["status"] == "rejected" and "Not a current employee" in body["message"]
    assert body["access_token"] is None
    row = only_request(db_session)
    assert row.decided_by_username == "admin" and row.decision_reason == "Not a current employee"


def test_revoke_ends_existing_sessions(client, db_session, mailbox):
    make_employee(db_session)
    sign_in(client, mailbox)
    access = only_request(db_session)
    approve(client, access.id)
    token = sign_in(client, mailbox).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get(f"{API}/auth/me", headers=headers).status_code == 200

    revoke = client.post(f"{API}/access-requests/{access.id}/revoke", json={"reason": "Left the company"})
    assert revoke.status_code == 200 and revoke.json()["status"] == "REVOKED"
    assert client.get(f"{API}/auth/me", headers=headers).status_code == 401
    assert sign_in(client, mailbox).json()["status"] == "revoked"


def test_unmatched_request_needs_employee_selection(client, db_session, mailbox):
    sign_in(client, mailbox, "stranger@gmail.com")
    access = only_request(db_session)
    assert approve(client, access.id).status_code == 400

    employee = make_employee(db_session, personal="other@gmail.com")
    assert approve(client, access.id, employee_id=employee.id).status_code == 200
    assert only_request(db_session).employee_id == employee.id


def test_approval_creates_missing_login_but_refuses_inactive_employee_or_disabled_login(client, db_session, mailbox):
    make_employee(db_session, login=False)
    sign_in(client, mailbox)
    access = only_request(db_session)
    assert approve(client, access.id).status_code == 200
    logins = db_session.query(AdminUser).filter(AdminUser.employee_id.isnot(None)).all()
    assert [(u.username, u.role) for u in logins] == [("EMP1", ROLE_EMPLOYEE)]
    assert db_session.query(Employee).count() == 1  # no duplicate employee
    assert sign_in(client, mailbox).json()["status"] == "approved"

    client.post(f"{API}/access-requests/{access.id}/revoke", json={"reason": "test"})
    logins[0].is_active = False
    db_session.commit()
    assert approve(client, access.id).status_code == 409  # disabled login

    logins[0].is_active = True
    db_session.query(Employee).one().status = "Inactive"
    db_session.commit()
    assert approve(client, access.id).status_code == 409


def test_only_hr_can_manage_requests(client, db_session, mailbox):
    make_employee(db_session)
    sign_in(client, mailbox)
    access = only_request(db_session)
    employee_login = client.post(f"{API}/auth/login", json={"username": "EMP1", "password": "Temp1234x"},
                                 headers=NO_AUTH).json()
    headers = {"Authorization": f"Bearer {employee_login['access_token']}"}
    assert client.get(f"{API}/access-requests", headers=headers).status_code == 403
    assert client.post(f"{API}/access-requests/{access.id}/approve", json={}, headers=headers).status_code == 403
    assert client.get(f"{API}/access-requests", headers=NO_AUTH).status_code == 401


def test_list_shows_pending_with_employee_details(client, db_session, mailbox):
    make_employee(db_session)
    sign_in(client, mailbox)
    data = client.get(f"{API}/access-requests?status=pending").json()
    assert data["pending_count"] == 1
    item = data["items"][0]
    assert (item["email"], item["employee_code"], item["auth_method"]) == (EMAIL, "EMP1", "EMAIL_OTP")


def test_detail_includes_audit_history_and_is_hr_only(client, db_session, mailbox):
    make_employee(db_session)
    sign_in(client, mailbox)
    access = only_request(db_session)
    approve(client, access.id)
    detail = client.get(f"{API}/access-requests/{access.id}").json()
    assert detail["otp_verified"] is True and detail["status"] == "APPROVED"
    assert [h["action"] for h in detail["history"]] == ["access_request.create", "access_request.approve"]
    assert detail["history"][1]["actor_username"] == "admin"
    assert client.get(f"{API}/access-requests/9999").status_code == 404
    assert client.get(f"{API}/access-requests/{access.id}", headers=NO_AUTH).status_code == 401


# --- Microsoft company accounts ----------------------------------------------

def microsoft_login(client, monkeypatch, email="asha@staunchtec.com", oid=OID):
    claims = {"tid": TENANT, "oid": oid, "preferred_username": email}
    monkeypatch.setattr(auth_api, "validate_microsoft_access_token", lambda token, config: claims)
    return client.post(f"{API}/auth/microsoft/login", json={"microsoft_access_token": "x"}, headers=NO_AUTH)


def test_unlinked_company_account_is_pending_until_approved(client, db_session, monkeypatch):
    make_employee(db_session, personal=None, work="asha@staunchtec.com")
    response = microsoft_login(client, monkeypatch)
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "ACCESS_PENDING"

    access = only_request(db_session)
    assert (access.auth_method, access.status) == ("MICROSOFT", "PENDING")
    assert approve(client, access.id).status_code == 200

    response = microsoft_login(client, monkeypatch)
    assert response.status_code == 200
    user = db_session.query(AdminUser).filter_by(username="EMP1").one()
    db_session.refresh(user)
    assert user.microsoft_object_id == OID


def test_rejected_and_inactive_company_accounts(client, db_session, monkeypatch):
    make_employee(db_session, personal=None, work="asha@staunchtec.com")
    microsoft_login(client, monkeypatch)
    access = only_request(db_session)
    client.post(f"{API}/access-requests/{access.id}/reject", json={"reason": "No"})
    assert microsoft_login(client, monkeypatch).json()["detail"]["code"] == "ACCESS_REJECTED"

    db_session.query(Employee).one().status = "Inactive"
    db_session.commit()
    assert microsoft_login(client, monkeypatch).json()["detail"]["code"] == "EMPLOYEE_INACTIVE"


def test_suggestion_matches_exactly_one_work_email_but_never_links_automatically(client, db_session, monkeypatch):
    target = make_employee(db_session, code="STEMP0325", personal=None, work="hr.gurunathan@staunchtec.com", login=False)
    microsoft_login(client, monkeypatch, email="hr.gurunathan@staunchtec.com")
    access = only_request(db_session)
    access.employee_id = None  # the request predates the work email being saved
    db_session.commit()

    item = client.get(f"{API}/access-requests?status=pending").json()["items"][0]
    assert item["employee_id"] is None
    assert item["suggested_employee"] == {"id": target.id, "employee_code": "STEMP0325", "name": item["suggested_employee"]["name"]}
    assert client.get(f"{API}/access-requests/{access.id}").json()["suggested_employee"]["id"] == target.id
    assert approve(client, access.id).status_code == 400  # HR must still select the employee

    # An ambiguous email gives no suggestion.
    make_employee(db_session, code="EMP2", personal=None, work="hr.gurunathan@staunchtec.com", login=False)
    item = client.get(f"{API}/access-requests?status=pending").json()["items"][0]
    assert item["suggested_employee"] is None


def test_hr_links_unmatched_microsoft_request_to_employee_without_login(client, db_session, monkeypatch):
    employee = make_employee(db_session, code="STEMP0325", personal=None, work=None, login=False)
    microsoft_login(client, monkeypatch, email="hr.gurunathan@staunchtec.com")
    access = only_request(db_session)
    assert access.employee_id is None

    assert approve(client, access.id, employee_id=employee.id).status_code == 200
    assert microsoft_login(client, monkeypatch, email="hr.gurunathan@staunchtec.com").status_code == 200
    user = db_session.query(AdminUser).filter_by(username="STEMP0325").one()
    db_session.refresh(user)
    assert (user.employee_id, user.microsoft_object_id) == (employee.id, OID)
    assert db_session.query(Employee).count() == 1


def test_unknown_company_account_waits_for_hr_review(client, db_session, monkeypatch):
    response = microsoft_login(client, monkeypatch, email="new.joiner@staunchtec.com")
    assert response.json()["detail"]["code"] == "ACCESS_PENDING"
    assert only_request(db_session).employee_id is None


def test_foreign_domain_microsoft_account_creates_no_request(client, db_session, monkeypatch):
    response = microsoft_login(client, monkeypatch, email="someone@example.org")
    assert response.status_code == 403 and "not linked" in response.json()["detail"]
    assert db_session.query(AccessRequest).count() == 0
