"""Safety, isolation and recovery exercises for the Recruitment module."""
import io
from datetime import timedelta

import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

from app.core.config import settings
from app.models.email import EmailMessage, STATUS_QUEUED
from app.recruitment import files, operations, scheduler
from app.recruitment.common import now
from app.recruitment.records import Activity, CompanySettings, Dispatch, Document
from app.services.email.outbox import send_pending
from tests.recruitment_sinks import Mailbox, Scanner, enable_mailbox, local_service
from tests.test_recruitment_flow import (API, PUBLIC, PORTAL, apply, company, data, make_recruitment_org,
                                    provision)


def test_mail_failure_and_recovery(company, client, db_session, monkeypatch, seeded_admin):
    base, hr, *_ = company
    db = db_session
    monkeypatch.setattr(files, "scan", lambda _: "CLEAN")
    apply(client)
    with local_service(Mailbox) as smtp:
        enable_mailbox(db, smtp)
        smtp.reject = True
        for _ in range(2):
            assert send_pending(db)["retry"] == 1
        assert send_pending(db)["failed"] == 1
        assert not smtp.messages
        assert data(client.get(base + "/dashboard"))["metrics"]["Failed candidate emails"] == 1
        [failure] = data(client.get(base + "/deliveries"))
        assert set(failure) == {"id", "queued", "attempts"} and failure["attempts"] == 3
        retry = f"/deliveries/{failure['id']}/retry"
        assert client.post(base + retry, headers=hr).status_code == 403
        dept, _, manager = make_recruitment_org(db, "B")
        other = f"{API}/{provision(db, 'beta', dept, manager, seeded_admin).id}"
        assert data(client.get(other + "/deliveries")) == []
        assert client.post(other + retry).status_code == 404
        dispatch = db.query(Dispatch).one()
        dispatch.deadline = now() - timedelta(seconds=1)
        db.commit()
        assert client.post(base + retry).status_code == 404
        dispatch.deadline = None
        db.commit()
        smtp.reject = False
        data(client.post(base + retry))
        assert client.post(base + retry).status_code == 404
        assert db.query(EmailMessage).filter_by(status=STATUS_QUEUED).count() == 1
        assert send_pending(db)["sent"] == 1 and send_pending(db)["sent"] == 0
        [mail] = smtp.messages
        assert mail["To"] == "test@example.invalid" and mail["Subject"] == "Application received"
        assert db.query(Activity).filter_by(kind="delivery", action="RETRY").count() == 1
        assert len(data(client.get(base + "/applications"))) == 1
        operations.maintain(db, int(base.split("/")[-1]))
        assert db.query(Dispatch).count() == 0


def test_upload_recovery_and_guards(company, client, db_session, monkeypatch):
    base = company[0]
    db = db_session
    with local_service(Scanner) as scanner:
        monkeypatch.setattr(settings, "RECRUITMENT_CLAMD_HOST", scanner.server_address[0])
        monkeypatch.setattr(settings, "RECRUITMENT_CLAMD_PORT", scanner.server_address[1])
        assert files.scan(b"x" * 131073) == "CLEAN"
        assert len(scanner.messages[-1]) == 131073
        assert files.scan(b"truncated") == "QUARANTINE"
        assert files.scan(b"blocked") == "BLOCKED"
        for payload in (b"invalid", b"%PDF-blocked", b"%PDF-" + bytes(10 * 1024 * 1024)):
            file = UploadFile(io.BytesIO(payload), headers=Headers({"content-type": "application/pdf"}))
            with pytest.raises(HTTPException) as err:
                files.upload(db, file, 1, "Resume")
            assert err.value.status_code == 422
        with pytest.raises(HTTPException):
            files.archive_check(bytes(10 * 1024 * 1024 + 1), "xl/workbook.xml")
        scanner.reject = True
        apply(client)
        record = db.query(Document).one()
        path = base + f"/files/{record.id}"
        assert record.status == "QUARANTINE" and not record.content.startswith(b"%PDF-")
        assert client.get(path).status_code == 409
        scanner.reject = False
        operations.rescan(db, record.tenant_id)
        assert client.get(path).content == b"%PDF-1.5 test"
        assert db.query(Activity).filter_by(kind="file", action="CLEAN").count() == 1


def test_custom_domain_and_validation(company, client, db_session, seeded_admin):
    db = db_session
    dept, _, manager = make_recruitment_org(db, "B")
    other = provision(db, "beta", dept, manager, seeded_admin)
    config = db.get(CompanySettings, other.id)
    if not config:
        config = CompanySettings(tenant_id=other.id, config={})
        db.add(config)
    config.active, config.domain, config.verified_until = True, "jobs.example.invalid", now() + timedelta(days=1)
    db.commit()
    headers = {"host":config.domain}
    assert data(client.get(PUBLIC.replace("alpha", "beta"), headers=headers))["items"] == []
    assert client.get(PUBLIC, headers=headers).status_code == 404
    assert client.get(PUBLIC + "/qa-engineer", headers=headers).status_code == 404
    config.verified_until = now() - timedelta(minutes=1)
    db.commit()
    assert client.get(PUBLIC.replace("alpha", "beta"), headers=headers).status_code == 404
    error = client.post(PORTAL + "/verify", json={"token":"sensitive", "code":"private-input"})
    assert error.status_code == 422 and "private-input" not in error.text and "sensitive" not in error.text


def test_renewal_preserves_ownership_and_reports_failure_once(company, db_session, monkeypatch):
    from app.recruitment.common import utc
    db = db_session
    tid = int(company[0].split("/")[-1])
    site = db.get(CompanySettings, tid)
    site.domain = "careers.example.invalid"
    site.domain_nonce = "test-challenge"
    site.verified_until = now() + timedelta(hours=24)
    db.commit()
    monkeypatch.setattr("app.recruitment.sites.verify_txt", lambda host, key: False)
    operations.renew_domain(db, tid)
    operations.renew_domain(db, tid)
    assert db.query(Activity).filter_by(action="DOMAIN_CHECK_FAILED").count() == 1
    assert utc(site.verified_until) < now() + timedelta(days=2)
    monkeypatch.setattr("app.recruitment.sites.verify_txt",
                        lambda host, key: (host, key) == ("careers.example.invalid", "test-challenge"))
    operations.renew_domain(db, tid)
    assert utc(site.verified_until) > now() + timedelta(days=6)
    site.verified_until = now() - timedelta(seconds=1)
    db.commit()
    operations.renew_domain(db, tid)
    assert utc(site.verified_until) < now()


def test_readiness_reports_missing_installation_settings(company, db_session, monkeypatch, tmp_path):
    from app.recruitment.readiness import checks
    index = tmp_path / "index.html"
    index.write_text('<div id="root"></div>')
    monkeypatch.setattr(settings, "RECRUITMENT_WEB_INDEX", str(index))
    monkeypatch.setattr(settings, "APP_BASE_URL", "http://localhost:3000")
    with local_service(Scanner) as scanner:
        monkeypatch.setattr(settings, "RECRUITMENT_CLAMD_HOST", scanner.server_address[0])
        monkeypatch.setattr(settings, "RECRUITMENT_CLAMD_PORT", scanner.server_address[1])
        results = dict(checks(db_session, "alpha", external_jobs=True))
    assert not results["HTTPS application origin"]
    assert not results["SMTP enabled with transport encryption"]
    assert not results["Field key configured and distinct from the fixture key"]
    assert results["Scanner answers a harmless INSTREAM request"]
    assert results["Built careers index"]
    assert results["Active careers site with notice"]
    assert results["Active formula pay groups"] and results["Active work locations"]


def test_opt_in_jobs(monkeypatch):
    monkeypatch.setattr(settings, "RECRUITMENT_JOBS_ENABLED", False)
    assert scheduler.start() is None
    monkeypatch.setattr(settings, "RECRUITMENT_JOBS_ENABLED", True)
    running = scheduler.start()
    try:
        assert {j.id for j in running.get_jobs()} == {"recruitment_daily", "recruitment_delivery"}
        assert all(j.max_instances == 1 for j in running.get_jobs())
    finally:
        scheduler.shutdown()
    assert not running.running


def test_one_failed_company_does_not_block_next(company, db_session, monkeypatch, seeded_admin):
    from sqlalchemy.orm import sessionmaker
    db = db_session
    dept, _, manager = make_recruitment_org(db, "B")
    second = provision(db, "beta", dept, manager, seeded_admin)
    monkeypatch.setattr("app.core.db.SessionLocal", sessionmaker(bind=db.get_bind()))
    seen = []
    def job(session, tid):
        seen.append(tid)
        if tid != second.id:
            raise RuntimeError("synthetic failure")
    monkeypatch.setattr(operations, "maintain", job)
    with pytest.raises(RuntimeError, match="worker had failures"):
        operations.run(deliveries=False)
    assert sorted(seen) == sorted([int(company[0].split("/")[-1]), second.id])
