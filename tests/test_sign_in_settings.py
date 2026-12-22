"""Settings > Sign-in: each customer's own Microsoft app, email codes and guest accounts."""
from types import SimpleNamespace

import pytest

import app.api.v1.auth as auth_api
import app.core.microsoft_auth as microsoft_auth
import app.services.email_otp as otp_service
from app.core.security import create_access_token, hash_password
from app.models.access_request import AccessRequest
from app.models.employee import Employee
from app.models.user import ROLE_EMPLOYEE, ROLE_HR, AdminUser
from app.services import sign_in
from app.services.access_requests import product_name
from tests.sign_in_helpers import CLIENT_ID, TENANT_ID, enable_sign_in

API = "/api/v1"
NO_AUTH = {"Authorization": ""}
SETTINGS = {
    "microsoft_enabled": True, "microsoft_tenant_id": TENANT_ID.upper(), "microsoft_client_id": CLIENT_ID,
    "work_email_domains": ["@Example.com", "example.in"], "email_code_enabled": True,
    "guest_accounts_enabled": False,
}


def test_nothing_is_offered_until_hr_switches_it_on(client):
    assert client.get(f"{API}/auth/sign-in-options", headers=NO_AUTH).json() == {
        "microsoft": None, "email_code": False, "guest_accounts": False}
    token = {"microsoft_access_token": "x"}
    assert client.post(f"{API}/auth/microsoft/login", json=token, headers=NO_AUTH).status_code == 404
    assert client.post(f"{API}/auth/email-otp/request", json={"email": "a@b.com"}, headers=NO_AUTH).status_code == 404
    assert client.post(f"{API}/auth/email-otp/verify", json={"email": "a@b.com", "otp": "123456"},
                       headers=NO_AUTH).status_code == 404
    assert client.post(f"{API}/auth/microsoft/guest-invitation", json={"email": "a@b.com"},
                       headers=NO_AUTH).status_code == 404


def test_hr_saves_settings_and_login_page_gets_only_public_values(client):
    saved = client.put(f"{API}/settings/sign-in", json=SETTINGS)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["microsoft_tenant_id"] == TENANT_ID and body["work_email_domains"] == ["example.com", "example.in"]
    assert body["api_scope"] == f"api://{CLIENT_ID}/access_as_user"
    assert body["redirect_uri"].endswith("/redirect.html")
    assert client.get(f"{API}/auth/sign-in-options", headers=NO_AUTH).json() == {
        "microsoft": {"tenant_id": TENANT_ID, "client_id": CLIENT_ID}, "email_code": True, "guest_accounts": False}


@pytest.mark.parametrize("change, message", [
    ({"microsoft_tenant_id": "not-a-guid"}, "Directory (tenant) ID"),
    ({"microsoft_client_id": None}, "Application (client) ID"),
    ({"work_email_domains": ["bad domain"]}, "Not a valid email domain"),
    ({"microsoft_enabled": False, "guest_accounts_enabled": True}, "Turn on Microsoft sign-in"),
    ({"guest_accounts_enabled": True}, "Settings > Integrations > Outlook"),
])
def test_invalid_settings_are_refused(client, change, message):
    response = client.put(f"{API}/settings/sign-in", json={**SETTINGS, **change})
    assert response.status_code == 422 and message in response.json()["detail"]


def test_only_hr_manages_sign_in_settings(client, db_session):
    employee = Employee(employee_code="E1", first_name="A", last_name="B", status="Active")
    db_session.add(employee)
    db_session.flush()
    db_session.add(AdminUser(username="E1", hashed_password=hash_password("x"), role=ROLE_EMPLOYEE,
                             employee_id=employee.id, is_active=True))
    db_session.commit()
    token = create_access_token(subject="E1", extra_claims={"role": ROLE_EMPLOYEE, "tv": 0})
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get(f"{API}/settings/sign-in", headers=headers).status_code == 403
    assert client.put(f"{API}/settings/sign-in", json=SETTINGS, headers=headers).status_code == 403


def test_microsoft_token_is_checked_against_this_customers_app(client, db_session, monkeypatch):
    enable_sign_in(db_session)
    seen = []
    monkeypatch.setattr(auth_api, "validate_microsoft_access_token",
                        lambda token, config: seen.append(config) or {"tid": TENANT_ID, "oid": "o", "preferred_username": "x@other.com"})
    client.post(f"{API}/auth/microsoft/login", json={"microsoft_access_token": "x"}, headers=NO_AUTH)
    assert seen == [sign_in.MicrosoftConfig(tenant_id=TENANT_ID, client_id=CLIENT_ID)]


def test_signing_keys_are_cached_per_tenant(monkeypatch):
    fetched = []

    def fake_get(url, timeout):
        fetched.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"keys": [{"kid": url}]})

    monkeypatch.setattr(microsoft_auth, "_jwks", {})
    monkeypatch.setattr(microsoft_auth.httpx, "get", fake_get)
    a = microsoft_auth.get_microsoft_signing_keys("tenant-a")
    b = microsoft_auth.get_microsoft_signing_keys("tenant-b")
    assert microsoft_auth.get_microsoft_signing_keys("tenant-a") is a
    assert a != b and len(fetched) == 2 and "tenant-b" in fetched[1]


def test_work_domain_is_per_customer(db_session):
    enable_sign_in(db_session, domains="example.com,example.in")
    assert sign_in.is_company_email(db_session, "a@EXAMPLE.in")
    assert not sign_in.is_company_email(db_session, "a@staunchtec.com")


def _approved_email_code_login(db_session, role):
    employee = Employee(employee_code="H1", first_name="H", last_name="R", personal_email="hr.home@gmail.com",
                        status="Active")
    db_session.add(employee)
    db_session.flush()
    db_session.add(AdminUser(username="H1", hashed_password=hash_password("x"), role=role,
                             employee_id=employee.id, is_active=True))
    db_session.add(AccessRequest(email="hr.home@gmail.com", auth_method="EMAIL_OTP", status="APPROVED",
                                 employee_id=employee.id))
    db_session.commit()


def test_email_code_never_opens_an_hr_login(client, db_session, monkeypatch):
    enable_sign_in(db_session)
    _approved_email_code_login(db_session, ROLE_HR)
    codes = []
    monkeypatch.setattr(otp_service, "can_send", lambda cfg: True)
    monkeypatch.setattr(otp_service, "deliver",
                        lambda db, cfg, message: codes.append(message.html.split("code is ")[1].split(".")[0]))
    monkeypatch.setattr(otp_service.settings, "EMAIL_OTP_RESEND_SECONDS", 0)
    client.post(f"{API}/auth/email-otp/request", json={"email": "hr.home@gmail.com"}, headers=NO_AUTH)
    body = client.post(f"{API}/auth/email-otp/verify", json={"email": "hr.home@gmail.com", "otp": codes[-1]},
                       headers=NO_AUTH).json()
    assert body["access_token"] is None and "HR accounts" in body["message"]

    forged = create_access_token(subject="H1", extra_claims={"role": ROLE_HR, "tv": 0, "auth_method": "email_otp"})
    assert client.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_emails_use_the_customers_company_name(db_session):
    from app.services.payroll_settings import ensure_payslip_settings

    ensure_payslip_settings(db_session).company_name = "Acme Marine"
    db_session.commit()
    assert product_name(db_session) == "Acme Marine HRMS"
