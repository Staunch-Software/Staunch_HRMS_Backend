"""Appointment letters as a SaaS feature: per-customer storage, module switch,
in-app template approval, approver notice, two-person approval, PDF password."""
import base64
from datetime import date
from io import BytesIO
from types import SimpleNamespace

from pypdf import PdfReader

from app.control import service
from app.control.db import control_session
from app.control.registry import reset_registry
from app.core import tenancy
from app.core.config import settings
from app.models.notification import Notification
from app.models.user import AdminUser
from app.services.appointment_letter import delivery, storage
from app.services.approval_settings import update_settings
from app.services.payroll_settings import ensure_payslip_settings
from tests.saas_helpers import API, bearer, customers, login, site  # noqa: F401
from tests.test_appointment_letter_api import _headers
from tests.test_appointment_letter_email import ME, _emails, _enable_email, _to_approved, people  # noqa: F401
from tests.test_appointment_letter_hr_input import BASE, _body, hr, provisioned, staff  # noqa: F401


def test_storage_is_per_customer_in_multi_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    assert storage.storage_root() == tmp_path
    monkeypatch.setattr(tenancy, "is_multi_tenant", lambda: True)
    monkeypatch.setattr(tenancy, "require_tenant", lambda: SimpleNamespace(slug="acme"))
    assert storage.storage_root() == tmp_path / "customers" / "acme"
    monkeypatch.setattr(settings, "APPOINTMENT_LETTER_PRIVATE_ROOT", str(tmp_path / "private"))
    assert storage.storage_root() == tmp_path / "private" / "customers" / "acme"


def test_hr_approves_the_standard_template_in_the_app(client, hr):
    before = client.get(f"{BASE}/templates/standard")
    assert before.status_code == 200, before.text
    assert before.json()["approved"] is False
    assert base64.b64decode(before.json()["pdf_base64"]).startswith(b"%PDF")
    assert client.get(f"{BASE}/templates").json() == []

    approved = client.post(f"{BASE}/templates/standard/approve")
    assert approved.status_code == 200 and approved.json()["action"] == "created"
    after = client.get(f"{BASE}/templates/standard").json()
    assert after["approved"] is True and after["approved_by"] == hr.username
    assert [t["name"] for t in client.get(f"{BASE}/templates").json()] == ["Standard Appointment Letter"]
    assert client.post(f"{BASE}/templates/standard/approve").json()["action"] == "unchanged"


def test_approver_is_notified_when_a_letter_is_submitted(client, db_session, people, provisioned):
    employee, manager_user, _ = people
    version_id = client.post(BASE, json=_body(employee, provisioned)).json()["id"]
    assert client.post(f"{BASE}/{version_id}/generate").status_code == 200
    token = client.get(f"{BASE}/{version_id}/preview").json()["preview_token"]
    assert client.post(f"{BASE}/{version_id}/submit", json={
        "manager_employee_id": manager_user.employee_id, "preview_token": token}).status_code == 200
    notice = db_session.query(Notification).filter_by(user_id=manager_user.id,
                                                      type="APPOINTMENT_LETTER_REVIEW").one()
    assert "Asha" in notice.message and "salary" not in notice.message.lower()


def test_two_person_approval_needs_a_different_hr(client, db_session, people, provisioned):
    employee, manager_user, _ = people
    update_settings(db_session, {"payroll_maker_checker": True})
    second = AdminUser(username="hr.second", hashed_password="x", role="HR", is_active=True)
    db_session.add(second)
    db_session.commit()
    version_id = _to_approved(client, employee, provisioned, manager_user)
    own = client.post(f"{BASE}/{version_id}/decision", json={"approve": True})
    assert own.status_code == 409 and "different HR person" in own.json()["detail"]
    other = client.post(f"{BASE}/{version_id}/decision", headers=_headers(second), json={"approve": True})
    assert other.status_code == 200, other.text


def test_nobody_approves_their_own_letter(client, db_session, people, provisioned, hr):
    employee, manager_user, employee_user = people
    version_id = _to_approved(client, employee, provisioned, manager_user)
    employee_user.employee_id = None
    db_session.flush()
    hr.employee_id = employee.id
    db_session.commit()
    own = client.post(f"{BASE}/{version_id}/decision", json={"approve": True})
    assert own.status_code == 409 and "your own" in own.json()["detail"]


def test_emailed_letter_follows_the_payslip_pdf_password(client, db_session, people, provisioned):
    employee, manager_user, _ = people
    employee.date_of_birth = date(1990, 3, 5)
    ensure_payslip_settings(db_session).pdf_password = "DOB"
    db_session.commit()
    _enable_email(db_session)
    version_id = _to_approved(client, employee, provisioned, manager_user)
    assert client.post(f"{BASE}/{version_id}/decision", json={"approve": True}).status_code == 200
    assert client.post(f"{BASE}/{version_id}/publish").status_code == 200
    message = _emails(db_session)[0]
    assert "date of birth" in message.text
    _, pdf = delivery.resolve_attachment(db_session, message.attachment_ref)
    reader = PdfReader(BytesIO(pdf))
    assert reader.is_encrypted and reader.decrypt("05031990")
    portal_copy = client.get(f"{BASE}/{version_id}/pdf")
    assert portal_copy.status_code == 200 and not PdfReader(BytesIO(portal_copy.content)).is_encrypted


def test_letters_follow_the_payroll_module(customers):
    with control_session() as session:
        service.set_modules(session, "alpha", {"payroll": False})
        session.commit()
    reset_registry()
    with site("alpha") as alpha:
        headers = bearer(login(alpha, "alpha").json()["access_token"])
        assert alpha.get(f"{API}/appointment-letters/templates", headers=headers).status_code == 403
        assert alpha.get(f"{API}/me/appointment-letters", headers=headers).status_code == 403
    with site("beta") as beta:
        headers = bearer(login(beta, "beta").json()["access_token"])
        assert beta.get(f"{API}/appointment-letters/templates", headers=headers).status_code == 200
