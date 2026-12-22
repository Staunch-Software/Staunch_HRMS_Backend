import hashlib
from datetime import datetime, timezone
from io import BytesIO

import pytest
from pypdf import PdfWriter
from pypdf.actions import JavaScript
from sqlalchemy import update

from app.core.security import issue_token
from app.core.crypto import encrypt_bytes
from app.models.appointment_letter import AppointmentLetterTemplate, AppointmentLetterVersion
from app.models.employee import Employee
from app.models.notification import Notification
from app.models.user import AdminUser
from app.services.appointment_letter import storage
from tests.appointment_helpers import FULL_COMPENSATION, FULL_TERMS, complete_employee


def _pdf(active=False):
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    if active:
        writer.add_open_action(JavaScript("app.alert('unsafe')"))
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


def _headers(user):
    return {"Authorization": f"Bearer {issue_token(user)}"}


@pytest.mark.parametrize("reject_stage", ["manager", "hr"])
@pytest.mark.parametrize("empty_periods", [False, True])
def test_appointment_workflow_api(client, db_session, seeded_admin, monkeypatch, tmp_path, reject_stage, empty_periods):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    manager = complete_employee(db_session, "API-MGR", "Manager")
    employee = complete_employee(db_session, "API-EMP", "Employee", reporting_manager_id=manager.id)
    other = complete_employee(db_session, "API-OTHER", "Other")
    users = [
        AdminUser(username=f"api-{e.employee_code}", hashed_password="synthetic",
                  employee_id=e.id, role="EMPLOYEE", is_active=True)
        for e in (employee, manager, other)
    ]
    content = "<html><body>Appointment for {{ employee.name }}</body></html>"
    template = AppointmentLetterTemplate(
        template_code="API", name="Approved", version_number=1, content=content,
        content_sha256=hashlib.sha256(content.encode()).hexdigest(), status="DRAFT",
    )
    db_session.add_all([*users, template])
    db_session.flush()
    template.status = "APPROVED"
    template.approved_by_user_id = seeded_admin.id
    template.approved_by_username = seeded_admin.username
    template.approved_at = datetime.now(timezone.utc)
    alternative = AppointmentLetterTemplate(
        template_code="API-ALT", name="Alternative", version_number=1, content=content,
        content_sha256=hashlib.sha256(content.encode()).hexdigest(), status="DRAFT",
    )
    db_session.add(alternative)
    db_session.flush()
    alternative.status = "APPROVED"
    alternative.approved_by_user_id = seeded_admin.id
    alternative.approved_by_username = seeded_admin.username
    alternative.approved_at = datetime.now(timezone.utc)
    db_session.commit()
    employee_user, manager_user, other_user = users
    base = "/api/v1/appointment-letters"
    terms = dict(FULL_TERMS)
    if empty_periods:
        terms.update(probation_period="", notice_period=None)
    body = {"employee_id": employee.id, "template_id": template.id,
            "compensation": FULL_COMPENSATION, "terms": terms}
    assert client.post(base, json=body, headers=_headers(employee_user)).status_code == 403
    created = client.post(base, json=body)
    assert created.status_code == 201, created.text
    version_id = created.json()["id"]
    assert client.post(f"{base}/{version_id}/generate").status_code == 200
    preview = client.get(f"{base}/{version_id}/preview")
    assert preview.status_code == 200, preview.text
    stale = preview.json()["preview_token"]
    body["template_id"] = alternative.id
    body["terms"] = {**terms, "terms_and_conditions": ["Changed terms"]}
    assert client.put(f"{base}/{version_id}", json=body).status_code == 200
    assert client.post(f"{base}/{version_id}/submit", json={
        "manager_employee_id": manager.id, "preview_token": stale
    }).status_code == 409
    assert client.post(f"{base}/{version_id}/generate").status_code == 200
    token = client.get(f"{base}/{version_id}/preview").json()["preview_token"]
    submitted = client.post(f"{base}/{version_id}/submit", json={
        "manager_employee_id": manager.id, "preview_token": token
    })
    assert submitted.status_code == 200, submitted.text
    me = "/api/v1/me/appointment-letters"
    assert client.get(me, headers=_headers(employee_user)).json() == []
    assert client.get(f"{me}/{version_id}/pdf", headers=_headers(employee_user)).status_code == 404
    assert client.get(f"{me}/pending", headers=_headers(other_user)).json() == []
    assert client.get(f"{me}/{version_id}/review", headers=_headers(other_user)).status_code == 404
    assert client.post(f"{me}/{version_id}/decision", headers=_headers(manager_user),
                       json={"approve": True, "preview_token": "invalid"}).status_code == 409
    review = client.get(f"{me}/{version_id}/review", headers=_headers(manager_user))
    assert review.status_code == 200, review.text
    assert review.json()["pdf_base64"].startswith("JVBER")
    assert client.post(f"{me}/{version_id}/decision", headers=_headers(other_user),
                       json={"approve": True, "preview_token": review.json()["preview_token"]}).status_code == 404
    assert client.get(f"{base}/{version_id}", headers=_headers(other_user)).status_code == 403
    rejected = client.post(f"{me}/{version_id}/decision", headers=_headers(manager_user),
                           json={"approve": reject_stage == "hr", "comment": "Please correct",
                                 "preview_token": review.json()["preview_token"]})
    assert rejected.status_code == 200, rejected.text
    if reject_stage == "hr":
        rejected = client.post(f"{base}/{version_id}/decision", json={
            "approve": False, "comment": "Please correct"
        })
        assert rejected.status_code == 200, rejected.text
    correction = client.post(f"{base}/{version_id}/correction", json=body)
    assert correction.status_code == 201, correction.text
    assert correction.json()["supersedes_version_id"] == version_id
    version_id = correction.json()["id"]
    assert client.post(f"{base}/{version_id}/generate").status_code == 200
    new_preview = client.get(f"{base}/{version_id}/preview").json()["preview_token"]
    assert client.post(f"{base}/{version_id}/submit", json={
        "manager_employee_id": manager.id, "preview_token": new_preview
    }).status_code == 200
    assert client.post(f"{me}/{version_id}/decision", headers=_headers(manager_user),
                       json={"approve": True, "preview_token": review.json()["preview_token"]}).status_code == 409
    review = client.get(f"{me}/{version_id}/review", headers=_headers(manager_user))
    decided = client.post(f"{me}/{version_id}/decision", headers=_headers(manager_user),
                         json={"approve": True, "preview_token": review.json()["preview_token"]})
    assert decided.status_code == 200, decided.text
    assert client.post(f"{base}/{version_id}/decision", json={"approve": True}).status_code == 200
    assert db_session.query(Notification).filter_by(
        user_id=employee_user.id, type="APPOINTMENT_LETTER_PUBLISHED"
    ).count() == 0
    published = client.post(f"{base}/{version_id}/publish")
    assert published.status_code == 200, published.text
    assert client.post(f"{base}/{version_id}/publish").status_code == 200
    assert db_session.query(Notification).filter_by(
        user_id=employee_user.id, type="APPOINTMENT_LETTER_PUBLISHED"
    ).count() == 1
    assert len(client.get(me, headers=_headers(employee_user)).json()) == 1
    assert client.get(f"{me}/{version_id}/pdf", headers=_headers(employee_user)).content.startswith(b"%PDF-")
    assert client.get(f"{me}/{version_id}/pdf", headers=_headers(other_user)).status_code == 404
    assert client.get(f"{base}/{version_id}").json()["events"][-1]["action"] == "PUBLISHED"
    version = db_session.get(AppointmentLetterVersion, version_id)
    (tmp_path / version.pdf_storage_key).write_bytes(encrypt_bytes(b"%PDF-1.7\nchanged"))
    assert client.get(f"{me}/{version_id}/pdf", headers=_headers(employee_user)).status_code == 409


def test_uploaded_letter_validation_and_full_workflow(client, db_session, seeded_admin, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    manager = complete_employee(db_session, "UPLOAD-MGR", "Manager")
    employee = complete_employee(db_session, "UPLOAD-EMP", "Employee", reporting_manager_id=manager.id)
    employee_user = AdminUser(username="upload-employee", hashed_password="synthetic",
                              employee_id=employee.id, role="EMPLOYEE", is_active=True)
    manager_user = AdminUser(username="upload-manager", hashed_password="synthetic",
                             employee_id=manager.id, role="EMPLOYEE", is_active=True)
    db_session.add_all([employee_user, manager_user])
    db_session.commit()
    base = "/api/v1/appointment-letters"
    created = client.post(base, json={
        "employee_id": employee.id, "source_type": "UPLOAD", "template_id": None,
        "compensation": {}, "terms": {},
    })
    assert created.status_code == 201, created.text
    version_id = created.json()["id"]
    upload = f"{base}/{version_id}/upload"
    assert client.post(upload, headers=_headers(employee_user),
                       files={"file": ("x.pdf", _pdf(), "application/pdf")}).status_code == 403
    assert client.post(upload, files={"file": ("x.pdf", _pdf(), "text/plain")}).status_code == 415
    assert client.post(upload, files={"file": ("x.pdf", b"not pdf", "application/pdf")}).status_code == 422
    assert client.post(upload, files={"file": ("x.pdf", b"%PDF-1.7\nbroken\n%%EOF", "application/pdf")}).status_code == 422
    assert client.post(upload, files={"file": ("x.pdf", _pdf(active=True), "application/pdf")}).status_code == 422
    assert client.post(upload, files={"file": ("x.pdf", b"x" * (10 * 1024 * 1024 + 1), "application/pdf")}).status_code == 413
    pdf = _pdf()
    uploaded = client.post(upload, files={"file": ("letter.pdf", pdf, "application/pdf")})
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["source_type"] == "UPLOAD"
    version = db_session.get(AppointmentLetterVersion, version_id)
    old_key = version.pdf_storage_key
    assert version.pdf_sha256 == hashlib.sha256(pdf).hexdigest()
    assert (tmp_path / old_key).read_bytes().startswith(b"enc:v1:")
    token = client.get(f"{base}/{version_id}/preview").json()["preview_token"]
    replaced = client.post(upload, files={"file": ("new.pdf", pdf, "application/pdf")})
    assert replaced.status_code == 200, replaced.text
    db_session.refresh(version)
    assert version.pdf_storage_key != old_key and (tmp_path / old_key).exists()
    assert client.post(f"{base}/{version_id}/submit", json={
        "manager_employee_id": manager.id, "preview_token": token,
    }).status_code == 409
    token = client.get(f"{base}/{version_id}/preview").json()["preview_token"]
    assert client.post(f"{base}/{version_id}/submit", json={
        "manager_employee_id": employee.id, "preview_token": token,
    }).status_code == 422
    assert client.post(f"{base}/{version_id}/submit", json={
        "manager_employee_id": manager.id, "preview_token": token,
    }).status_code == 200
    assert client.post(upload, files={"file": ("x.pdf", pdf, "application/pdf")}).status_code == 409
    me = "/api/v1/me/appointment-letters"
    assert client.get(me, headers=_headers(employee_user)).json() == []
    db_session.execute(update(AppointmentLetterVersion).where(
        AppointmentLetterVersion.id == version_id
    ).values(assigned_manager_employee_id=employee.id))
    db_session.commit()
    assert client.get(f"{me}/{version_id}/review", headers=_headers(employee_user)).status_code == 403
    for approve in (True, False):
        assert client.post(f"{me}/{version_id}/decision", headers=_headers(employee_user), json={
            "approve": approve, "comment": "Reason", "preview_token": "invalid",
        }).status_code == 403
    db_session.execute(update(AppointmentLetterVersion).where(
        AppointmentLetterVersion.id == version_id
    ).values(assigned_manager_employee_id=manager.id))
    db_session.commit()
    review = client.get(f"{me}/{version_id}/review", headers=_headers(manager_user))
    assert review.status_code == 200, review.text
    assert client.post(f"{me}/{version_id}/decision", headers=_headers(manager_user), json={
        "approve": True, "preview_token": review.json()["preview_token"],
    }).status_code == 200
    assert client.post(f"{base}/{version_id}/decision", json={"approve": True}).status_code == 200
    assert client.post(f"{base}/{version_id}/publish").status_code == 200
    assert client.get(f"{me}/{version_id}/pdf", headers=_headers(employee_user)).content == pdf
    db_session.execute(update(AppointmentLetterVersion).where(
        AppointmentLetterVersion.id == version_id
    ).values(pdf_snapshot_sha256=None))
    db_session.commit()
    detail = client.get(f"{base}/{version_id}")
    assert detail.json()["quarantine_reason"] == "Submitted PDF snapshot binding is missing or invalid."
    assert client.get(f"{base}/{version_id}", headers=_headers(employee_user)).status_code == 403
    assert client.get(f"{me}/{version_id}/pdf", headers=_headers(employee_user)).status_code == 409
    assert client.post(f"{base}/{version_id}/correction", json={
        "employee_id": employee.id, "source_type": "UPLOAD", "template_id": None,
        "compensation": {}, "terms": {},
    }).status_code == 409
