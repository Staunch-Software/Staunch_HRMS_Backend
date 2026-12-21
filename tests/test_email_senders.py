"""Multiple email senders: automatic sender per email type, HR-chosen sender
for announcements, backend validation, no erpsupport, and the outbox still
retrying / tracking delivery."""
import smtplib

import pytest
from types import SimpleNamespace
from app.core.config import settings as app_settings
from app.models.email import EmailMessage
from app.services.email import outbox, senders
from tests.leave_helpers import API
from tests.test_email import FakeSMTP, _clear, _configure, _messages, fake_smtp  # noqa: F401

HR = "hr@staunchtec.com"
GURU = "hr.gurunathan@staunchtec.com"
RETIRED = "erpsupport@staunchtec.com"


def _send(db):
    return outbox.send_pending(db)


def test_automatic_sender_by_email_type():
    for category in ("LOGIN_OTP", "ACCESS_REQUEST", "MANAGER_REMINDER", "HR_SUMMARY", "leave_decided", None):
        assert senders.resolve_sender(category) == HR
    assert senders.resolve_sender("HR_DIRECT") == GURU
    assert senders.resolve_sender("HR_ANNOUNCEMENT", HR) == HR
    assert senders.resolve_sender("HR_ANNOUNCEMENT", GURU.upper()) == GURU


@pytest.mark.parametrize("bad", [RETIRED, "someone@gmail.com", "hr@staunchtec.com.evil.io", "  "])
def test_invalid_senders_are_rejected(bad):
    with pytest.raises(senders.SenderError):
        senders.resolve_sender("HR_ANNOUNCEMENT", bad)
    with pytest.raises(senders.SenderError):
        senders.validate(bad)


def test_automatic_categories_cannot_be_redirected():
    with pytest.raises(senders.SenderError):
        senders.resolve_sender("LOGIN_OTP", GURU)
    with pytest.raises(senders.SenderError):
        senders.resolve_sender("HR_DIRECT", HR)


def test_otp_and_access_notices_are_queued_from_hr_mailbox(db_session):
    _clear(db_session)
    otp = outbox.queue(db_session, "a@gmail.com", "Code", "<p>1</p>", category="LOGIN_OTP")
    access = outbox.queue(db_session, "a@gmail.com", "Approved", "<p>1</p>", category="ACCESS_REQUEST")
    db_session.commit()
    assert otp.sender_address == HR and access.sender_address == HR


def test_delivery_is_from_the_message_sender_not_the_settings_mailbox(db_session, fake_smtp):
    _configure(db_session, from_address=RETIRED, reply_to=None)
    _clear(db_session)
    outbox.queue(db_session, "a@gmail.com", "Code", "<p>1</p>", category="LOGIN_OTP")
    outbox.queue(db_session, "b@staunch.test", "Hello", "<p>1</p>", category="HR_DIRECT")
    db_session.commit()
    assert _send(db_session)["sent"] == 2
    froms = [str(m["From"]) for m in fake_smtp.sent]
    assert froms == [f"HR Department <{HR}>", f"Gurunathan <{GURU}>"]
    assert all(RETIRED not in str(m) for m in fake_smtp.sent)
    assert [m.sender_address for m in _messages(db_session)] == [HR, GURU]


def test_legacy_rows_without_a_sender_resolve_from_category(db_session, fake_smtp):
    _configure(db_session)
    _clear(db_session)
    db_session.add(EmailMessage(to_address="a@x.test", subject="Old", html="<p>x</p>", status="QUEUED",
                                attempts=0, category="HR_DIRECT"))
    db_session.commit()
    assert _send(db_session)["sent"] == 1
    assert str(fake_smtp.sent[0]["From"]).endswith(f"<{GURU}>")


def test_oauth_authenticates_as_the_sender_mailbox(db_session, fake_smtp, monkeypatch):
    seen = []

    class OAuthSMTP(FakeSMTP):
        def auth(self, mechanism, authobject, initial_response_ok=True):
            seen.append(authobject())
    monkeypatch.setattr(smtplib, "SMTP", OAuthSMTP)
    monkeypatch.setattr(outbox, "_get_oauth_access_token", lambda oauth=None: "tok")

    monkeypatch.setattr(
        outbox,
        "integration_settings",
        lambda db=None: type("OAuthSettings", (), {"EMAIL_SMTP_AUTH_MODE": "OAUTH2"})(),
)


    _configure(db_session, username=RETIRED)
    _clear(db_session)
    outbox.queue(db_session, "a@gmail.com", "Code", "<p>1</p>", category="LOGIN_OTP")
    outbox.queue(db_session, "b@staunch.test", "Hi", "<p>1</p>", category="HR_DIRECT")
    db_session.commit()
    assert _send(db_session)["sent"] == 2
    assert [s.split("\x01")[0] for s in seen] == [f"user={HR}", f"user={GURU}"]
    assert RETIRED not in "".join(seen)


def test_retired_sender_stored_on_a_message_is_never_sent(db_session, fake_smtp):
    _configure(db_session)
    _clear(db_session)
    db_session.add(EmailMessage(to_address="a@x.test", subject="Old", html="<p>x</p>", status="QUEUED",
                                attempts=0, category="LOGIN_OTP", sender_address=RETIRED))
    db_session.commit()
    assert _send(db_session)["retry"] == 1
    assert fake_smtp.sent == []
    assert "authorized sender" in _messages(db_session)[0].last_error


def test_retired_mailbox_in_settings_cannot_be_used_or_replied_to(db_session, fake_smtp):
    _configure(db_session, username=RETIRED, from_address=RETIRED, reply_to=RETIRED)
    _clear(db_session)
    outbox.queue(db_session, "a@gmail.com", "Code", "<p>1</p>", category="LOGIN_OTP")
    db_session.commit()
    assert _send(db_session)["retry"] == 1  # password mode refuses the retired login
    assert fake_smtp.sent == [] and fake_smtp.logins == []
    row = _messages(db_session)[0]
    assert "retired mailbox" in row.last_error
    mime = outbox.build_mime(outbox.email_settings(db_session), row)
    assert mime["Reply-To"] is None and RETIRED not in str(mime)


def test_oauth_requests_the_exchange_online_scope(monkeypatch):
    calls = []

    class Client:
        def acquire_token_for_client(self, scopes):
            calls.append(scopes)
            return {"access_token": "tok"}

    monkeypatch.setattr(app_settings, "EMAIL_OAUTH_TENANT_ID", "t")
    monkeypatch.setattr(app_settings, "EMAIL_OAUTH_CLIENT_ID", "c")
    monkeypatch.setattr(app_settings, "EMAIL_OAUTH_CLIENT_SECRET", "s")
    monkeypatch.setattr(outbox, "_oauth_client", lambda *a: Client())
    assert outbox._get_oauth_access_token() == "tok"
    assert calls == [["https://outlook.office365.com/.default"]]


def test_retry_and_tracking_keep_the_sender(client, db_session, fake_smtp):
    _configure(db_session)
    _clear(db_session)
    outbox.queue(db_session, "a@x.test", "One", "<p>1</p>", category="HR_DIRECT")
    db_session.commit()
    fake_smtp.fail_send = smtplib.SMTPRecipientsRefused({"a@x.test": (550, b"no")})
    for _ in range(3):
        _send(db_session)
    message = _messages(db_session)[0]
    assert message.status == "FAILED" and message.sender_address == GURU
    fake_smtp.fail_send = None
    assert client.post(f"{API}/email-messages/{message.id}/retry").status_code == 200
    assert _send(db_session)["sent"] == 1
    db_session.expire_all()
    done = _messages(db_session)[0]
    assert done.status == "SENT" and done.sent_at is not None and done.sender_address == GURU
    listed = client.get(f"{API}/email-messages").json()["items"][0]
    assert listed["sender_address"] == GURU and listed["status"] == "SENT"


def test_send_endpoint_announcement_accepts_both_senders(client, db_session):
    _clear(db_session)
    for sender in (HR, GURU):
        res = client.post(f"{API}/email/send", json={
            "kind": "ANNOUNCEMENT", "to": ["a@x.test", "b@x.test"], "subject": "Holiday", "body": "Office closed.",
            "sender": sender})
        assert res.status_code == 200, res.text
        assert res.json() == {"queued": 2, "sender": sender}
    rows = _messages(db_session)
    assert [r.sender_address for r in rows] == [HR, HR, GURU, GURU]
    assert {r.category for r in rows} == {"HR_ANNOUNCEMENT"}


def test_send_endpoint_validates_the_sender(client, db_session):
    _clear(db_session)
    body = {"kind": "ANNOUNCEMENT", "to": ["a@x.test"], "subject": "S", "body": "B"}
    assert client.post(f"{API}/email/send", json={**body, "sender": RETIRED}).status_code == 400
    assert client.post(f"{API}/email/send", json={**body, "sender": "x@gmail.com"}).status_code == 400
    assert client.post(f"{API}/email/send", json=body).status_code == 400
    assert client.post(f"{API}/email/send", json={**body, "kind": "DIRECT", "sender": HR}).status_code == 400
    assert client.post(f"{API}/email/send", json={**body, "kind": "DIRECT", "to": ["a@x.test", "b@x.test"]}
                       ).status_code == 400
    assert _messages(db_session) == []


def test_individual_hr_message_uses_gurunathan(client, db_session):
    _clear(db_session)
    res = client.post(f"{API}/email/send", json={"kind": "DIRECT", "to": ["a@x.test"], "subject": "Hi",
                                                  "body": "Please call me."})
    assert res.status_code == 200 and res.json()["sender"] == GURU
    assert _messages(db_session)[0].sender_address == GURU


def test_test_email_sender_is_validated(client, db_session, fake_smtp):
    _configure(db_session)
    assert client.post(f"{API}/settings/email/test", json={"to": "a@x.test", "sender": RETIRED}).status_code == 400
    ok = client.post(f"{API}/settings/email/test", json={"to": "a@x.test", "sender": GURU})
    assert ok.json()["ok"] is True
    assert str(fake_smtp.sent[-1]["From"]).endswith(f"<{GURU}>")


def test_senders_endpoint_is_hr_only(client, db_session):
    data = client.get(f"{API}/email/senders").json()
    assert [s["address"] for s in data["senders"]] == [HR, GURU]
    from tests.leave_helpers import bearer, make_employee, make_user, token_for
    employee = make_employee(db_session, "E77", "Ravi")
    make_user(db_session, "ravi77", employee)
    headers = bearer(token_for(client, "ravi77"))
    assert client.get(f"{API}/email/senders", headers=headers).status_code == 403
    assert client.post(f"{API}/email/send", headers=headers, json={
        "kind": "DIRECT", "to": ["a@x.test"], "subject": "s", "body": "b"}).status_code == 403
