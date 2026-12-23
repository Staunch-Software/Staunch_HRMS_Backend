"""Sender mailboxes per customer (Settings > Email) and HR Send email:
announcements from a chosen mailbox, one-to-one messages from the mailbox set
for them, the main mailbox unchanged, and no fallback when a mailbox is
removed."""
from email.utils import parseaddr
from types import SimpleNamespace

import pytest

from app.models.audit import AuditLog
from app.models.email import CATEGORY_ANNOUNCEMENT, CATEGORY_HR_MESSAGE, MAX_SENDERS, EmailMessage, EmailSender
from app.services.email import outbox
from tests.leave_helpers import API, bearer, make_department, make_employee, make_location, make_user, token_for
from tests.test_email import PASSWORD, FakeSMTP, _configure, fake_smtp  # noqa: F401

SENDERS = f"{API}/settings/email/senders"


def _add(client, address="HR@Acme.test", name="HR Department", direct=False):
    return client.post(SENDERS, json={"address": address, "display_name": name, "use_for_direct": direct})


def _employee(db, code, first, email=None, **kwargs):
    employee = make_employee(db, code, first, **kwargs)
    employee.work_email = email
    db.commit()
    return employee


def _send(client, **body):
    payload = {"kind": "ANNOUNCEMENT", "audience": "ALL", "subject": "Office closed", "body": "Line one\n\nLine two"}
    payload.update(body)
    return client.post(f"{API}/email/send", json=payload)


def _from(mime):
    return parseaddr(mime["From"])


# --- settings ------------------------------------------------------------

def test_add_update_remove_sender_mailboxes(client, db_session):
    _configure(db_session, from_address="main@acme.test", username="main@acme.test")
    listing = _add(client).json()
    assert listing["main"]["address"] == "main@acme.test"
    assert [(s["address"], s["display_name"]) for s in listing["senders"]] == [("hr@acme.test", "HR Department")]
    assert _add(client, "hr@acme.test").status_code == 409
    assert _add(client, "MAIN@acme.test").status_code == 400
    assert _add(client, "not-an-email").status_code == 422

    first = listing["senders"][0]["id"]
    second = _add(client, "priya@acme.test", "Priya (HR)", direct=True).json()
    assert [s["use_for_direct"] for s in second["senders"]] == [False, True]  # sorted by name: "HR..." before "Priya"
    moved = client.put(f"{SENDERS}/{first}", json={"address": "hr@acme.test", "display_name": "HR Department",
                                                   "use_for_direct": True}).json()
    assert {s["address"]: s["use_for_direct"] for s in moved["senders"]} == {"hr@acme.test": True,
                                                                            "priya@acme.test": False}
    assert client.delete(f"{SENDERS}/{first}").status_code == 204
    assert [s["address"] for s in client.get(SENDERS).json()["senders"]] == ["priya@acme.test"]
    actions = [a for (a,) in db_session.query(AuditLog.action)
               .filter(AuditLog.action.like("email_sender.%")).order_by(AuditLog.id)]
    assert actions == ["email_sender.create", "email_sender.create", "email_sender.update", "email_sender.delete"]


def test_sender_settings_are_hr_only_and_limited(client, db_session):
    employee = make_employee(db_session, "E9", "Ravi")
    make_user(db_session, "ravi", employee)
    headers = bearer(token_for(client, "ravi"))
    assert client.get(SENDERS, headers=headers).status_code == 403
    assert client.post(f"{API}/email/send", headers=headers, json={}).status_code == 403
    assert client.get(f"{API}/email/compose-options", headers=headers).status_code == 403
    for n in range(MAX_SENDERS):
        db_session.add(EmailSender(address=f"m{n}@acme.test", display_name=f"M{n}"))
    db_session.commit()
    assert _add(client, "one-more@acme.test").status_code == 400


# --- sending -------------------------------------------------------------

def test_main_mailbox_is_unchanged(db_session, fake_smtp):
    _configure(db_session, from_name="Acme HRMS", reply_to="team@acme.test")
    outbox.queue(db_session, "a@acme.test", "Hi", "<p>Hi</p>")
    db_session.commit()
    assert outbox.send_pending(db_session)["sent"] == 1
    mime = fake_smtp.sent[0]
    assert _from(mime) == ("Acme HRMS", "hrms@staunch.test")
    assert mime["Reply-To"] == "team@acme.test"
    assert fake_smtp.logins == [("hrms@staunch.test", PASSWORD)]


def test_announcement_from_a_chosen_mailbox(client, db_session, fake_smtp):
    _configure(db_session, reply_to="team@acme.test")
    sender_id = _add(client, "hr@acme.test", "HR Department").json()["senders"][0]["id"]
    sales, chennai = make_department(db_session, "SAL"), make_location(db_session)
    _employee(db_session, "E1", "Anu", "anu@acme.test", department=sales, location=chennai)
    _employee(db_session, "E2", "Bala", "bala@acme.test", location=chennai)
    _employee(db_session, "E3", "Chitra", None, department=sales)
    _employee(db_session, "E4", "Dev", "dev@acme.test", status="Inactive", department=sales)

    preview = _send(client, sender_id=sender_id, dry_run=True).json()
    assert (preview["recipients"], preview["queued"], preview["without_email_count"]) == (2, 0, 1)
    assert preview["without_email"][0]["employee_code"] == "E3"
    assert preview["sender"]["address"] == "hr@acme.test"
    assert db_session.query(EmailMessage).count() == 0
    assert _send(client, audience="DEPARTMENT", department_id=sales.id, dry_run=True).json()["recipients"] == 1
    assert _send(client, audience="LOCATION", work_location_id=chennai.id, dry_run=True).json()["recipients"] == 2
    assert _send(client, audience="DEPARTMENT", dry_run=True).status_code == 400
    assert _send(client, sender_id=999).status_code == 400

    sent = _send(client, sender_id=sender_id).json()
    assert sent["queued"] == 2
    rows = db_session.query(EmailMessage).order_by(EmailMessage.id).all()
    assert {(r.to_address, r.sender_address, r.category) for r in rows} == {
        ("anu@acme.test", "hr@acme.test", CATEGORY_ANNOUNCEMENT), ("bala@acme.test", "hr@acme.test",
                                                                  CATEGORY_ANNOUNCEMENT)}
    assert "Dear Anu," in rows[0].text and "Line two" in rows[0].text and "automated message" not in rows[0].html
    assert outbox.send_pending(db_session)["sent"] == 2
    mime = fake_smtp.sent[0]
    assert _from(mime) == ("HR Department", "hr@acme.test")
    assert mime["Reply-To"] is None
    assert fake_smtp.logins[0] == ("hrms@staunch.test", PASSWORD)
    assert client.get(f"{API}/email-messages").json()["items"][0]["sender_address"] == "hr@acme.test"


def test_direct_message_uses_the_mailbox_set_for_it(client, db_session, fake_smtp):
    _configure(db_session)
    anu = _employee(db_session, "E1", "Anu", "anu@acme.test")
    bala = _employee(db_session, "E2", "Bala", "bala@acme.test", status="Inactive")
    direct = dict(kind="DIRECT", audience="EMPLOYEES")
    assert _send(client, employee_ids=[anu.id], **direct).json()["sender"]["address"] == "hrms@staunch.test"

    _add(client, "priya@acme.test", "Priya (HR)", direct=True)
    _add(client, "hr@acme.test", "HR Department")
    other = db_session.query(EmailSender).filter_by(address="hr@acme.test").one()
    assert _send(client, employee_ids=[anu.id], sender_id=other.id, **direct).status_code == 400
    assert _send(client, employee_ids=[anu.id, bala.id], **direct).status_code == 400
    assert _send(client, employee_ids=[], **direct).status_code == 400
    assert _send(client, employee_ids=[4242], **direct).status_code == 400
    result = _send(client, employee_ids=[bala.id], **direct).json()  # chosen by name: any status
    assert result["sender"] == {"id": result["sender"]["id"], "address": "priya@acme.test", "name": "Priya (HR)"}
    message = db_session.query(EmailMessage).filter_by(to_address="bala@acme.test").one()
    assert (message.category, message.sender_address, message.employee_id) == (CATEGORY_HR_MESSAGE,
                                                                               "priya@acme.test", bala.id)
    options = client.get(f"{API}/email/compose-options").json()
    assert [s["address"] for s in options["senders"]] == ["hrms@staunch.test", "hr@acme.test", "priya@acme.test"]
    assert options["direct_sender"]["address"] == "priya@acme.test" and options["email_enabled"] is True


def test_nothing_is_queued_while_email_is_off(client, db_session):
    _configure(db_session, enabled=False)
    _employee(db_session, "E1", "Anu", "anu@acme.test")
    assert _send(client, dry_run=True).json()["recipients"] == 1
    assert _send(client).status_code == 409
    assert db_session.query(EmailMessage).count() == 0


def test_removed_mailbox_never_falls_back(client, db_session, fake_smtp):
    _configure(db_session)
    sender_id = _add(client, "hr@acme.test").json()["senders"][0]["id"]
    _employee(db_session, "E1", "Anu", "anu@acme.test")
    _send(client, sender_id=sender_id)
    assert client.delete(f"{SENDERS}/{sender_id}").status_code == 409
    assert client.put(f"{SENDERS}/{sender_id}", json={"address": "new@acme.test", "display_name": "X",
                                                      "use_for_direct": False}).status_code == 409
    db_session.query(EmailSender).delete()
    db_session.commit()
    stats = outbox.send_pending(db_session)
    assert stats["sent"] == 0 and fake_smtp.sent == []
    message = db_session.query(EmailMessage).one()
    assert "no longer in Settings > Email" in message.last_error


def test_oauth_signs_in_as_the_sending_mailbox(client, db_session, monkeypatch):
    auths = []

    class OAuthSMTP(FakeSMTP):
        def auth(self, mechanism, authobject, initial_response_ok=True):
            auths.append(authobject().split("\x01")[0])

    import smtplib
    monkeypatch.setattr(smtplib, "SMTP", OAuthSMTP)
    oauth = SimpleNamespace(EMAIL_SMTP_AUTH_MODE="OAUTH2")
    monkeypatch.setattr(outbox, "integration_settings", lambda db=None: oauth)
    monkeypatch.setattr(outbox, "_get_oauth_access_token", lambda integrations: "token")
    _configure(db_session, password=None)
    _add(client, "hr@acme.test")
    outbox.queue(db_session, "a@acme.test", "Main", "<p>x</p>")
    outbox.queue(db_session, "b@acme.test", "Extra", "<p>x</p>", sender_address="HR@acme.test")
    db_session.commit()
    assert outbox.send_pending(db_session)["sent"] == 2
    assert auths == ["user=hrms@staunch.test", "user=hr@acme.test"]


def test_test_email_from_a_sender_mailbox(client, db_session, fake_smtp):
    _configure(db_session, enabled=False)
    sender_id = _add(client, "hr@acme.test", "HR Department").json()["senders"][0]["id"]
    result = client.post(f"{SENDERS}/{sender_id}/test", json={"to": "me@acme.test"}).json()
    assert result["ok"] is True
    assert _from(fake_smtp.sent[0]) == ("HR Department", "hr@acme.test")
    fake_smtp.fail_login = True
    failed = client.post(f"{SENDERS}/{sender_id}/test", json={"to": "me@acme.test"}).json()
    assert failed["ok"] is False and PASSWORD not in failed["message"]
    assert client.post(f"{SENDERS}/999/test", json={"to": "me@acme.test"}).status_code == 404


@pytest.mark.parametrize("body", [
    {"kind": "OTHER"},
    {"subject": ""},
    {"body": "   "},
    {"audience": "EVERYONE"},
    {"unexpected": 1},
])
def test_send_validation(client, db_session, body):
    _configure(db_session)
    assert _send(client, **body).status_code == 422
