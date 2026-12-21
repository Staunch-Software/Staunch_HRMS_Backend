"""Email: settings (password write-only), test email, outbox send / retry /
failure with a fake SMTP server, workflow email hooks, payslip emails and
the daily reminder / HR summary."""
import io
import smtplib
from datetime import date, datetime

import pytest
from pypdf import PdfReader
from sqlalchemy import text

from app.core.config import settings as app_settings
from app.models.audit import AuditLog
from app.models.email import EmailMessage
from app.services.email import daily, outbox
from app.services.email.payslips import on_run_status_changed
from app.services.email.settings import ensure_email_settings
from app.services.leave.workflow import apply_leave, manager_decide
from app.services.payroll_settings import ensure_payslip_settings
from tests.leave_helpers import API, credit, make_department, make_employee, make_user, seed_types
from tests.test_payslips import _run
from tests.test_tds import _schedule

PASSWORD = "Sup3r-Secret-pw"
TODAY = date(2026, 11, 2)
MON9 = date(2026, 11, 9)


class FakeSMTP:
    sent: list = []
    logins: list = []
    connections: int = 0
    fail_login = False
    fail_send = None

    def __init__(self, host, port, timeout=None):
        FakeSMTP.connections += 1
        self.host, self.port, self.timeout, self.tls = host, port, timeout, False

    def ehlo(self):
        return 250, b"ok"

    def starttls(self, context=None):
        self.tls = True

    def login(self, username, password):
        FakeSMTP.logins.append((username, password))
        if FakeSMTP.fail_login:
            raise smtplib.SMTPAuthenticationError(535, b"5.7.139 Authentication unsuccessful")

    def send_message(self, message):
        if FakeSMTP.fail_send is not None:
            raise FakeSMTP.fail_send
        assert self.tls, "STARTTLS must run before sending"
        FakeSMTP.sent.append(message)

    def quit(self):
        pass


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.logins, FakeSMTP.connections = [], [], 0
    FakeSMTP.fail_login, FakeSMTP.fail_send = False, None
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(app_settings, "EMAIL_SMTP_AUTH_MODE", "PASSWORD")  # .env may select OAUTH2
    return FakeSMTP


def _configure(db, **overrides):
    row = ensure_email_settings(db)
    values = dict(enabled=True, username="hrms@staunch.test", password=PASSWORD, from_address="hrms@staunch.test")
    values.update(overrides)
    for key, value in values.items():
        setattr(row, key, value)
    db.commit()
    return row


def _messages(db):
    return db.query(EmailMessage).order_by(EmailMessage.id).all()


def _clear(db):
    db.query(EmailMessage).delete()
    db.commit()
    db.expunge_all()


# --- settings ------------------------------------------------------------

def _payload(**extra):
    body = {"enabled": True, "host": "smtp.office365.com", "port": 587, "security": "STARTTLS",
            "username": "hrms@staunch.test", "from_address": "hrms@staunch.test", "from_name": "Staunch HRMS",
            "reply_to": "", "notify_request_submitted": True, "notify_request_decided": True,
            "payslip_on_release": False, "manager_daily_reminder": True, "reminder_time": "09:30",
            "hr_daily_summary": True}
    body.update(extra)
    return body


def test_settings_defaults_and_password_is_write_only(client, db_session):
    first = client.get(f"{API}/settings/email").json()
    assert first["host"] == "smtp.office365.com" and first["port"] == 587 and first["security"] == "STARTTLS"
    assert first["from_name"] == "Staunch HRMS" and first["reminder_time"] == "09:30" and not first["enabled"]
    assert first["has_password"] is False and "password" not in first

    saved = client.put(f"{API}/settings/email", json=_payload(password=PASSWORD))
    assert saved.status_code == 200, saved.text
    assert saved.json()["has_password"] is True and "password" not in saved.json()
    assert PASSWORD not in saved.text and PASSWORD not in client.get(f"{API}/settings/email").text
    raw = db_session.execute(text("SELECT password FROM email_settings")).scalar()
    assert raw.startswith("enc:v1:") and PASSWORD not in raw

    kept = client.put(f"{API}/settings/email", json=_payload(from_name="HR Team"))
    assert kept.json()["has_password"] is True and kept.json()["from_name"] == "HR Team"
    cleared = client.put(f"{API}/settings/email", json=_payload(enabled=False, password=""))
    assert cleared.json()["has_password"] is False

    entries = db_session.query(AuditLog).filter(AuditLog.action == "email_settings.update").all()
    assert len(entries) == 3
    assert all(PASSWORD not in (e.summary + str(e.details)) for e in entries)
    assert entries[0].details["password"] == {"from": None, "to": "changed"}


def test_settings_validation_and_hr_only(client, db_session):
    assert client.put(f"{API}/settings/email", json=_payload(reminder_time="25:00")).status_code == 422
    assert client.put(f"{API}/settings/email", json=_payload(from_address="not-an-email")).status_code == 422
    off = client.put(f"{API}/settings/email", json=_payload(username="", from_address=""))
    assert off.status_code == 400
    employee = make_employee(db_session, "E9", "Ravi")
    make_user(db_session, "ravi", employee)
    from tests.leave_helpers import bearer, token_for
    headers = bearer(token_for(client, "ravi"))
    assert client.get(f"{API}/settings/email", headers=headers).status_code == 403
    assert client.get(f"{API}/email-messages", headers=headers).status_code == 403


def test_test_email_sends_now_and_reports_failure_without_secrets(client, db_session, fake_smtp):
    client.put(f"{API}/settings/email", json=_payload(enabled=False, password=PASSWORD))
    ok = client.post(f"{API}/settings/email/test", json={"to": "me@staunch.test"}).json()
    assert ok["ok"] is True
    [mime] = fake_smtp.sent
    assert mime["To"] == "me@staunch.test" and "HR Department <hr@staunchtec.com>" == mime["From"]
    assert fake_smtp.logins == [("hrms@staunch.test", PASSWORD)]

    fake_smtp.fail_login = True
    bad = client.post(f"{API}/settings/email/test", json={"to": "me@staunch.test"}).json()
    assert bad["ok"] is False and "SMTPAuthenticationError" in bad["message"] and "SMTP AUTH" in bad["message"]
    assert PASSWORD not in bad["message"]
    statuses = [(m.category, m.status) for m in _messages(db_session)]
    assert statuses == [("TEST", "SENT"), ("TEST", "FAILED")]
    assert db_session.query(AuditLog).filter(AuditLog.action == "email_settings.test").count() == 2


# --- outbox --------------------------------------------------------------

def test_queue_then_send_pending(db_session, fake_smtp):
    _configure(db_session, reply_to="hr@staunch.test")
    outbox.queue(db_session, "a@staunch.test", "One", "<p>one</p>", "one")
    outbox.queue(db_session, "b@staunch.test", "Two", "<p>two</p>", "two")
    db_session.commit()
    assert fake_smtp.sent == []
    stats = outbox.send_pending(db_session)
    assert stats == {"sent": 2, "failed": 0, "retry": 0}
    assert [m.status for m in _messages(db_session)] == ["SENT", "SENT"]
    assert all(m.sent_at and m.attempts == 1 for m in _messages(db_session))
    first = fake_smtp.sent[0]
    assert first["Reply-To"] == "hr@staunch.test" and first["Subject"] == "One"
    assert first.get_body(("html",)).get_content().strip() == "<p>one</p>"
    assert outbox.send_pending(db_session) == {"sent": 0, "failed": 0, "retry": 0}


def test_failures_retry_then_fail_and_hr_can_retry(client, db_session, fake_smtp):
    _configure(db_session)
    outbox.queue(db_session, "a@staunch.test", "One", "<p>one</p>")
    db_session.commit()
    fake_smtp.fail_send = smtplib.SMTPRecipientsRefused({"a@staunch.test": (550, b"mailbox " + PASSWORD.encode())})
    for attempt in (1, 2):
        assert outbox.send_pending(db_session)["retry"] == 1
        message = _messages(db_session)[0]
        assert message.status == "QUEUED" and message.attempts == attempt
    assert outbox.send_pending(db_session)["failed"] == 1
    message = _messages(db_session)[0]
    assert message.status == "FAILED" and message.attempts == 3
    assert "SMTPRecipientsRefused" in message.last_error and PASSWORD not in message.last_error
    assert outbox.send_pending(db_session) == {"sent": 0, "failed": 0, "retry": 0}

    listing = client.get(f"{API}/email-messages", params={"status": "FAILED"}).json()
    assert listing["total"] == 1 and listing["counts"]["FAILED"] == 1 and "html" not in listing["items"][0]
    retried = client.post(f"{API}/email-messages/{message.id}/retry").json()
    assert retried["status"] == "QUEUED" and retried["attempts"] == 0 and retried["last_error"] is None
    fake_smtp.fail_send = None
    assert outbox.send_pending(db_session)["sent"] == 1
    assert client.post(f"{API}/email-messages/{message.id}/retry").status_code == 409


def test_connection_error_stops_the_batch(db_session, fake_smtp):
    _configure(db_session)
    for n in range(3):
        outbox.queue(db_session, f"p{n}@staunch.test", "Hi", "<p>hi</p>")
    db_session.commit()
    fake_smtp.fail_send = smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
    assert outbox.send_pending(db_session) == {"sent": 0, "failed": 0, "retry": 1}
    assert [m.attempts for m in _messages(db_session)] == [1, 0, 0]


def test_nothing_sent_while_email_is_off(db_session, fake_smtp):
    _configure(db_session, enabled=False)
    outbox.queue(db_session, "a@staunch.test", "One", "<p>one</p>")
    db_session.commit()
    assert outbox.send_pending(db_session) == {"sent": 0, "failed": 0, "retry": 0}
    assert _messages(db_session)[0].status == "QUEUED" and fake_smtp.connections == 0


# --- workflow hooks ------------------------------------------------------

@pytest.fixture()
def org(db_session):
    db = db_session
    types = seed_types(db)
    manager = make_employee(db, "M1", "Meena")
    manager.work_email = "meena@staunch.test"
    employee = make_employee(db, "E1", "Asha", manager=manager, department=make_department(db, "OPS", manager))
    employee.personal_email = "asha@home.test"
    db.commit()
    users = {"manager": make_user(db, "mgr", manager), "employee": make_user(db, "emp", employee),
             "hr": make_user(db, "hr@staunch.test", role="HR")}
    credit(db, employee, types["CL"], 12, 2026)
    return {"db": db, "types": types, "manager": manager, "employee": employee, "users": users}


def _apply(o):
    return apply_leave(o["db"], employee=o["employee"], user=o["users"]["employee"],
                       leave_type_id=o["types"]["CL"].id, from_date=MON9, from_half="FULL", to_date=MON9,
                       to_half="FULL", reason="test", today=TODAY)


def test_workflow_events_queue_emails(org):
    db = org["db"]
    _configure(db)
    application = _apply(org)
    db.commit()
    [to_manager] = _messages(db)
    assert to_manager.to_address == "meena@staunch.test" and to_manager.category == "LEAVE_SUBMITTED"
    assert to_manager.subject.startswith("Leave request from Asha (E1)")
    assert f"{app_settings.APP_BASE_URL}/portal/team-approvals" in to_manager.html
    assert to_manager.related_type == "leave" and to_manager.related_id == str(application.id)
    assert "Staunch Technologies Pvt Ltd" in to_manager.html and "#2563eb" in to_manager.html

    manager_decide(db, application, org["users"]["manager"], True, "ok")
    db.commit()
    later = _messages(db)[1:]
    assert sorted((m.to_address, m.category) for m in later) == [
        ("asha@home.test", "LEAVE_MANAGER_APPROVED"), ("hr@staunch.test", "LEAVE_PENDING_HR")]


def test_workflow_email_toggles_are_respected(org):
    db = org["db"]
    _configure(db, notify_request_submitted=False)
    application = _apply(org)
    db.commit()
    assert _messages(db) == []
    ensure_email_settings(db).notify_request_decided = False
    ensure_email_settings(db).notify_request_submitted = True
    db.commit()
    manager_decide(db, application, org["users"]["manager"], False, "no")
    db.commit()
    assert _messages(db) == []


def test_workflow_queues_nothing_when_email_is_off_or_no_address(org):
    db = org["db"]
    _configure(db, enabled=False)
    _apply(org)
    db.commit()
    assert _messages(db) == []
    _configure(db)
    org["manager"].work_email = None
    db.commit()
    from app.models.leave import LeaveApplication
    second = apply_leave(db, employee=org["employee"], user=org["users"]["employee"],
                         leave_type_id=org["types"]["CL"].id, from_date=date(2026, 11, 10), from_half="FULL",
                         to_date=date(2026, 11, 10), to_half="FULL", reason="x", today=TODAY)
    db.commit()
    assert isinstance(second, LeaveApplication) and _messages(db) == []


# --- payslips ------------------------------------------------------------

@pytest.fixture()
def payslip_org(db_session):
    db = db_session
    asha = make_employee(db, "ST0100", first="Asha", joined=date(2024, 6, 1))
    asha.pan_number, asha.work_email = "ABCDE1234F", "asha@staunch.test"
    ravi = make_employee(db, "ST0101", first="Ravi", joined=date(2024, 6, 1))
    db.commit()
    schedule = _schedule(db)
    run = _run(db, schedule, asha, date(2026, 10, 31), "Approved")
    from app.models.payroll_run import PayrollRunLineItem
    db.add(PayrollRunLineItem(payroll_run_id=run.id, employee_id=ravi.id, employee_snapshot={"employee_code": "ST0101"},
                              gross_earnings=1000, total_deductions=0, total_reimbursements=0, net_pay=1000,
                              status="Included", computation_breakdown=[]))
    ensure_payslip_settings(db).pdf_password = "PAN"
    db.commit()
    return {"run": run, "asha": asha, "ravi": ravi}


def test_payslip_email_attaches_password_protected_pdf(client, db_session, payslip_org, fake_smtp):
    run = payslip_org["run"]
    off = client.post(f"{API}/payroll-runs/{run.id}/payslips/email", json={})
    assert off.status_code == 409 and "switched off" in off.json()["detail"]
    _configure(db_session)

    summary = client.get(f"{API}/payroll-runs/{run.id}/payslips/email-summary").json()
    assert summary["total"] == 2 and summary["with_email"] == 1 and summary["released"]
    assert [p["employee_code"] for p in summary["without_email"]] == ["ST0101"]

    result = client.post(f"{API}/payroll-runs/{run.id}/payslips/email", json={}).json()
    assert result["queued"] == 1 and [p["employee_code"] for p in result["without_email"]] == ["ST0101"]
    again = client.post(f"{API}/payroll-runs/{run.id}/payslips/email",
                        json={"employee_ids": [payslip_org["asha"].id]}).json()
    assert again == {"queued": 0, "skipped": 1, "without_email": []}
    [message] = _messages(db_session)
    assert message.attachment_data is None and message.attachment_ref == f"payslip:{run.id}:{payslip_org['asha'].id}"
    assert "PAN in capital letters" in message.html and message.subject == "Payslip for October 2026"
    audit_entry = db_session.query(AuditLog).filter(AuditLog.action == "payslip.email").first()
    assert audit_entry is not None and "Queued 1 payslip email" in audit_entry.summary

    assert outbox.send_pending(db_session)["sent"] == 1
    [mime] = fake_smtp.sent
    [attachment] = list(mime.iter_attachments())
    assert attachment.get_filename().endswith(".pdf")
    reader = PdfReader(io.BytesIO(attachment.get_content()))
    assert reader.is_encrypted
    assert reader.decrypt("WRONG") == 0 and reader.decrypt("ABCDE1234F") != 0


def test_payslip_email_needs_a_released_run(client, db_session, payslip_org):
    _configure(db_session)
    run = payslip_org["run"]
    run.status = "Calculated"
    db_session.commit()
    response = client.post(f"{API}/payroll-runs/{run.id}/payslips/email", json={})
    assert response.status_code == 409 and "not released" in response.json()["detail"]


def test_payslips_auto_queued_on_approval_when_switched_on(client, db_session, payslip_org):
    run = payslip_org["run"]
    run.status = "Calculated"
    db_session.commit()
    _configure(db_session, payslip_on_release=False)
    assert client.post(f"{API}/payroll-runs/{run.id}/approve", json={}).status_code == 200
    assert _messages(db_session) == []

    run.status = "Calculated"
    ensure_email_settings(db_session).payslip_on_release = True
    db_session.commit()
    assert client.post(f"{API}/payroll-runs/{run.id}/approve", json={}).status_code == 200
    assert [m.category for m in _messages(db_session)] == ["PAYSLIP"]
    assert on_run_status_changed(db_session, run) == 0  # never twice for the same employee


# --- daily emails --------------------------------------------------------

def test_manager_reminder_and_hr_summary(org):
    db = org["db"]
    manager_user_id = org["users"]["manager"].id
    _configure(db)
    at = datetime(2026, 11, 3, 9, 31)
    assert daily.run_due(db, at) == {"manager_reminders": 0, "hr_summary": 0}
    assert _messages(db) == []

    _apply(org)
    db.commit()
    _clear(db)
    next_day = datetime(2026, 11, 4, 9, 29)
    assert daily.run_due(db, next_day) == {"manager_reminders": None, "hr_summary": None}
    result = daily.run_due(db, next_day.replace(minute=35))
    assert result == {"manager_reminders": 1, "hr_summary": 0}
    [reminder] = _messages(db)
    assert reminder.to_address == "meena@staunch.test" and reminder.category == "MANAGER_REMINDER"
    assert "1 request waiting for your approval" in reminder.subject
    assert "Asha (E1): Casual Leave, 09 Nov 2026 (1 day)" in reminder.html
    assert daily.run_due(db, next_day.replace(hour=10)) == {"manager_reminders": None, "hr_summary": None}

    from app.models.leave import LeaveApplication
    from app.models.user import AdminUser
    manager_decide(db, db.query(LeaveApplication).one(), db.get(AdminUser, manager_user_id), True, None)
    db.commit()
    _clear(db)
    result = daily.run_due(db, datetime(2026, 11, 5, 9, 30))
    assert result == {"manager_reminders": 0, "hr_summary": 1}
    [summary] = _messages(db)
    assert summary.to_address == "hr@staunch.test" and "1 leave request" in summary.html


def test_daily_emails_respect_switches_and_late_start(org):
    db = org["db"]
    _configure(db, manager_daily_reminder=False, hr_daily_summary=False)
    _apply(org)
    db.commit()
    _clear(db)
    assert daily.run_due(db, datetime(2026, 11, 4, 9, 45)) == {"manager_reminders": None, "hr_summary": None}
    ensure_email_settings(db).manager_daily_reminder = True
    db.commit()
    assert daily.run_due(db, datetime(2026, 11, 4, 18, 0))["manager_reminders"] is None
    assert _messages(db) == []
