import pytest

from app.models.appointment_letter import AppointmentLetterVersion
from app.models.email import EmailMessage
from app.models.user import AdminUser
from app.services.appointment_letter import delivery
from app.services.email import outbox
from app.services.email.settings import ensure_email_settings
from app.services.payroll_settings import payslip_settings
from tests.appointment_helpers import complete_employee
from tests.test_appointment_letter_api import _headers
from tests.test_appointment_letter_hr_input import BASE, _body, hr, provisioned, staff  # noqa: F401

ME = "/api/v1/me/appointment-letters"
PERSONAL = "asha.personal@example.test"


@pytest.fixture
def people(db_session, staff):  # noqa: F811
    employee, manager, manager_user = staff
    employee.personal_email = PERSONAL
    employee.work_email = "asha.work@example.test"
    employee_user = AdminUser(username="h-emp", hashed_password="x", employee_id=employee.id,
                              role="EMPLOYEE", is_active=True)
    db_session.add(employee_user)
    db_session.commit()
    return employee, manager_user, employee_user


def _emails(db):
    return db.query(EmailMessage).filter_by(category=delivery.CATEGORY).all()


def _to_approved(client, employee, template, manager_user):
    version_id = client.post(BASE, json=_body(employee, template)).json()["id"]
    assert client.post(f"{BASE}/{version_id}/generate").status_code == 200
    token = client.get(f"{BASE}/{version_id}/preview").json()["preview_token"]
    assert client.post(f"{BASE}/{version_id}/submit", json={
        "manager_employee_id": manager_user.employee_id, "preview_token": token}).status_code == 200
    review = client.get(f"{ME}/{version_id}/review", headers=_headers(manager_user)).json()
    assert client.post(f"{ME}/{version_id}/decision", headers=_headers(manager_user), json={
        "approve": True, "preview_token": review["preview_token"]}).status_code == 200
    return version_id


def _approved(client, db_session, people, provisioned):  # noqa: F811
    employee, manager_user, _ = people
    version_id = _to_approved(client, employee, provisioned, manager_user)
    assert client.post(f"{BASE}/{version_id}/decision", json={"approve": True}).status_code == 200
    assert _emails(db_session) == []
    return version_id


def _enable_email(db):
    row = ensure_email_settings(db)
    row.enabled, row.from_address = True, "hr@example.test"
    db.commit()


def test_nothing_is_emailed_before_publication_or_for_rejected_letters(client, db_session, people, provisioned):
    employee, manager_user, _ = people
    version_id = client.post(BASE, json=_body(employee, provisioned)).json()["id"]
    assert _emails(db_session) == []
    client.post(f"{BASE}/{version_id}/generate")
    token = client.get(f"{BASE}/{version_id}/preview").json()["preview_token"]
    client.post(f"{BASE}/{version_id}/submit", json={"manager_employee_id": manager_user.employee_id,
                                                    "preview_token": token})
    review = client.get(f"{ME}/{version_id}/review", headers=_headers(manager_user)).json()
    client.post(f"{ME}/{version_id}/decision", headers=_headers(manager_user), json={
        "approve": False, "comment": "Fix", "preview_token": review["preview_token"]})
    assert _emails(db_session) == []
    assert client.post(f"{BASE}/{version_id}/publish").status_code == 409
    assert _emails(db_session) == []
    assert client.get(f"{BASE}/{version_id}/email-status").json() == {"status": "NOT_APPLICABLE"}


def test_publish_queues_the_final_pdf_to_the_personal_email_once(client, db_session, people, provisioned, monkeypatch):
    employee, _, employee_user = people
    version_id = _approved(client, db_session, people, provisioned)
    assert client.post(f"{BASE}/{version_id}/publish").status_code == 200
    assert client.post(f"{BASE}/{version_id}/publish").status_code == 200
    rows = _emails(db_session)
    assert len(rows) == 1
    message = rows[0]
    assert message.to_address == PERSONAL and message.to_address != employee.work_email
    company = payslip_settings(db_session).company_name
    assert message.subject == f"Your Appointment Letter \u2013 {company}" and "Staunch" not in message.subject.replace(company, "")
    assert "Asha" in message.html and "Self-Service Portal" in message.html
    assert message.related_id == str(version_id) and message.status == "QUEUED"
    assert client.get(f"{BASE}/{version_id}/email-status").json()["status"] == "QUEUED"

    _enable_email(db_session)
    sent = []
    monkeypatch.setattr(outbox, "smtp_send", lambda settings, mime, integrations=None: sent.append(mime))
    assert outbox.send_pending(db_session)["sent"] == 1
    mime = sent[0]
    assert mime["To"] == PERSONAL
    attachment = next(part for part in mime.iter_attachments())
    expected = client.get(f"{ME}/{version_id}/pdf", headers=_headers(employee_user))
    assert expected.status_code == 200
    assert attachment.get_content() == expected.content
    status = client.get(f"{BASE}/{version_id}/email-status").json()
    assert status["status"] == "SENT" and status["sent_at"] and status["to_address"] == PERSONAL
    assert client.post(f"{BASE}/{version_id}/email/retry").status_code == 409
    assert len(_emails(db_session)) == 1


def test_missing_personal_email_is_skipped_without_failing_publication_and_can_be_retried(
        client, db_session, people, provisioned):
    employee, _, employee_user = people
    employee.personal_email = None
    db_session.commit()
    version_id = _approved(client, db_session, people, provisioned)
    assert client.post(f"{BASE}/{version_id}/publish").status_code == 200
    status = client.get(f"{BASE}/{version_id}/email-status").json()
    assert status["status"] == "SKIPPED" and status["to_address"] is None and "personal email" in status["reason"]
    assert len(client.get(ME, headers=_headers(employee_user)).json()) == 1
    assert client.post(f"{BASE}/{version_id}/email/retry").status_code == 409

    employee.personal_email = PERSONAL
    db_session.commit()
    retried = client.post(f"{BASE}/{version_id}/email/retry")
    assert retried.status_code == 200 and retried.json()["status"] == "QUEUED"
    assert retried.json()["to_address"] == PERSONAL
    assert len(_emails(db_session)) == 1


def test_invalid_personal_email_is_never_used_and_work_email_is_not_a_fallback(db_session, people):
    employee, _, _ = people
    for bad in ("not-an-email", "a@b", "two@x.com, three@y.com", "  "):
        employee.personal_email = bad
        assert delivery.personal_email(employee) is None
    employee.personal_email = None
    assert delivery.personal_email(employee) is None


def test_failed_send_is_recorded_and_retry_is_safe(client, db_session, people, provisioned, monkeypatch):
    version_id = _approved(client, db_session, people, provisioned)
    client.post(f"{BASE}/{version_id}/publish")
    _enable_email(db_session)

    def boom(settings, mime, integrations=None):
        raise RuntimeError("mailbox unavailable")
    monkeypatch.setattr(outbox, "smtp_send", boom)
    for _ in range(3):
        outbox.send_pending(db_session)
    status = client.get(f"{BASE}/{version_id}/email-status").json()
    assert status["status"] == "FAILED" and "mailbox unavailable" in status["reason"] and status["can_retry"]

    sent = []
    monkeypatch.setattr(outbox, "smtp_send", lambda settings, mime, integrations=None: sent.append(mime))
    assert client.post(f"{BASE}/{version_id}/email/retry").json()["status"] == "QUEUED"
    outbox.send_pending(db_session)
    assert len(sent) == 1 and len(_emails(db_session)) == 1
    assert client.get(f"{BASE}/{version_id}/email-status").json()["status"] == "SENT"


def test_email_status_and_retry_are_hr_only(client, db_session, people, provisioned):
    _, manager_user, employee_user = people
    version_id = _approved(client, db_session, people, provisioned)
    client.post(f"{BASE}/{version_id}/publish")
    for user in (manager_user, employee_user):
        assert client.get(f"{BASE}/{version_id}/email-status", headers=_headers(user)).status_code == 403
        assert client.post(f"{BASE}/{version_id}/email/retry", headers=_headers(user)).status_code == 403
