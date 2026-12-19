"""Release fixes: upload scanning fallback, Turnstile, identity matching."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.recruitment import captcha, files
from app.recruitment.joining import identity_value
from app.recruitment.common import activity_summary
from tests.test_recruitment_flow import company  # noqa: F401  (fixture)


@pytest.fixture
def scanner_down(monkeypatch):
    monkeypatch.setattr(files, "scan", lambda _content: files.UNAVAILABLE)


def test_fallback_accepts_pdf_and_images_unscanned(scanner_down, monkeypatch):
    monkeypatch.setattr(settings, "RECRUITMENT_SCAN_MODE", "fallback")
    assert files.scan_status(b"%PDF-1.4", files.PDF) == files.UNSCANNED
    assert files.scan_status(b"\x89PNG\r\n\x1a\n", "image/png") == files.UNSCANNED
    with pytest.raises(HTTPException) as refused:
        files.scan_status(b"PK", files.DOCX)
    assert refused.value.status_code == 422 and "PDF" in refused.value.detail
    assert files.readable(files.UNSCANNED) and not files.readable(files.QUARANTINE)


def test_required_mode_holds_uploads(scanner_down, monkeypatch):
    monkeypatch.setattr(settings, "RECRUITMENT_SCAN_MODE", "required")
    assert files.scan_status(b"%PDF-1.4", files.PDF) == files.QUARANTINE
    assert files.scan_status(b"PK", files.DOCX) == files.QUARANTINE


def test_scanner_result_wins_when_available(monkeypatch):
    monkeypatch.setattr(settings, "RECRUITMENT_SCAN_MODE", "fallback")
    monkeypatch.setattr(files, "scan", lambda _content: files.BLOCKED)
    assert files.scan_status(b"%PDF-1.4", files.PDF) == files.BLOCKED
    monkeypatch.setattr(files, "scan", lambda _content: files.CLEAN)
    assert files.scan_status(b"PK", files.DOCX) == files.CLEAN


def test_rescan_upgrades_unscanned_files(company, db_session, monkeypatch):
    from app.recruitment import operations
    from app.recruitment.records import Document
    from app.recruitment.models import RecruitmentTenant
    tenant = db_session.query(RecruitmentTenant).first()
    doc = Document(tenant_id=tenant.id, field="Resume", mime=files.PDF, digest="0" * 64, status=files.UNSCANNED)
    monkeypatch.setattr(operations, "read", lambda _doc: b"%PDF-1.4")
    from app.recruitment import storage
    storage.store(db_session, doc, b"%PDF-1.4")
    db_session.add(doc)
    db_session.commit()
    monkeypatch.setattr(operations, "scan", lambda _content: files.UNAVAILABLE)
    operations.rescan(db_session, tenant.id)
    assert db_session.get(Document, doc.id).status == files.UNSCANNED
    monkeypatch.setattr(operations, "scan", lambda _content: files.CLEAN)
    operations.rescan(db_session, tenant.id)
    assert db_session.get(Document, doc.id).status == files.CLEAN


def request_with(token=None):
    return SimpleNamespace(headers={captcha.HEADER: token} if token else {}, client=SimpleNamespace(host="203.0.113.5"))


def test_turnstile_is_off_without_keys(monkeypatch):
    monkeypatch.setattr(settings, "TURNSTILE_SITE_KEY", "")
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")
    captcha.verify(request_with(), "apply")
    assert captcha.site_key() == ""


def test_turnstile_checks_the_token(monkeypatch):
    monkeypatch.setattr(settings, "TURNSTILE_SITE_KEY", "site-key")
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "secret-key")
    assert captcha.site_key() == "site-key"
    with pytest.raises(HTTPException) as missing:
        captcha.verify(request_with(), "apply")
    assert missing.value.status_code == 400
    calls = []

    def answer(result):
        def siteverify(token, ip):
            calls.append((token, ip))
            return result
        return siteverify
    monkeypatch.setattr(captcha, "siteverify", answer({"success": True, "action": "apply"}))
    captcha.verify(request_with("tok"), "apply")
    assert calls == [("tok", "203.0.113.5")]
    monkeypatch.setattr(captcha, "siteverify", answer({"success": True, "action": "otp"}))
    with pytest.raises(HTTPException):
        captcha.verify(request_with("tok"), "apply")
    monkeypatch.setattr(captcha, "siteverify", answer({"success": False}))
    with pytest.raises(HTTPException):
        captcha.verify(request_with("tok"), "apply")

    def offline(token, ip):
        raise OSError("down")
    monkeypatch.setattr(captcha, "siteverify", offline)
    with pytest.raises(HTTPException) as down:
        captcha.verify(request_with("tok"), "apply")
    assert down.value.status_code == 503


def test_otp_needs_turnstile_when_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "TURNSTILE_SITE_KEY", "site-key")
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "secret-key")
    assert client.get("/api/v1/public/prejoin/captcha").json() == {"site_key": "site-key"}
    response = client.post("/api/v1/public/prejoin/otp", json={"token": "x" * 40})
    assert response.status_code == 400


def test_identity_values_ignore_case_and_spacing():
    assert identity_value("pan_number", " abcde 1234f ") == "ABCDE1234F"
    assert identity_value("aadhaar_number", "1234 5678-9012") == "123456789012"
    assert identity_value("pan_number", None) == ""


def test_activity_summary_names_record_and_action():
    assert activity_summary("prejoin", 4, "PAY_PROFILE_CREATED") == "Joining record #4: pay profile created"
    assert activity_summary("report", 0, "EXPORTED") == "Recruitment report: exported"
