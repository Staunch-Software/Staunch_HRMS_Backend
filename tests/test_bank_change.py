"""Bank account change requests: validation, the employee -> HR workflow, the
automatic update of the employee's existing bank record on approval, rejection,
masking / encryption, notifications and emails (including failed delivery)."""
import smtplib
from datetime import date

import pytest
from sqlalchemy import text

from app.models.audit import AuditLog
from app.models.bank_change import BankChangeRequest
from app.models.email import STATUS_QUEUED, STATUS_SENT, EmailMessage
from app.models.employee import EmployeeBankAccount
from app.models.notification import Notification
from app.services.email import outbox
from app.services.email.settings import ensure_email_settings
from tests.leave_helpers import API, bearer, make_department, make_employee, make_user, token_for

ME = f"{API}/me"
HR = f"{API}/hr/bank-change-requests"
OLD_NUMBER = "111122223333"
NEW_NUMBER = "998877665544"
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class World:
    pass


@pytest.fixture()
def w(client, db_session):
    db = db_session
    world = World()
    dept = make_department(db, "ENG", name="Engineering")
    world.employee = make_employee(db, "E1", "Ravi", department=dept)
    world.employee.personal_email = "ravi.personal@example.com"
    world.employee.work_email = "ravi.work@example.com"
    world.other = make_employee(db, "E2", "Other", department=dept)
    world.hr_employee = make_employee(db, "H1", "Hema", department=dept)
    db.add(EmployeeBankAccount(employee_id=world.employee.id, bank_name="Old Bank", account_holder_name="Ravi Kumar",
                               account_number=OLD_NUMBER, ifsc_code="HDFC0001234", branch_name="Old Branch",
                               account_type="Savings"))
    db.commit()
    world.users = {
        "employee": make_user(db, "u_employee", world.employee),
        "other": make_user(db, "u_other", world.other),
        "hr_employee": make_user(db, "u_hr_employee", world.hr_employee, role="HR"),
    }
    world.tokens = {key: token_for(client, f"u_{key}") for key in world.users}
    world.client, world.db = client, db

    def call(method, url, who=None, **kwargs):
        # who=None keeps the client's default login (the seeded HR admin).
        if who:
            kwargs["headers"] = bearer(world.tokens[who])
        return getattr(client, method)(url, **kwargs)

    world.call = call
    return world


def enable_email(db, **overrides):
    row = ensure_email_settings(db)
    for key, value in dict(enabled=True, username="hrms@staunch.test", password="pw-secret",
                           from_address="hrms@staunch.test", **overrides).items():
        setattr(row, key, value)
    db.commit()


def form(**overrides):
    data = {"account_holder_name": "Ravi Kumar", "bank_name": "State Bank of India", "account_number": NEW_NUMBER,
            "confirm_account_number": NEW_NUMBER, "ifsc_code": "SBIN0001234", "branch_name": "Anna Nagar",
            "document_type": "CANCELLED_CHEQUE", "employee_remarks": "Moved to a new bank"}
    data.update(overrides)
    return data


def submit(w, who="employee", data=None, document=("cheque.pdf", PDF, "application/pdf")):
    files = {"document": document} if document else None
    return w.call("post", f"{ME}/bank-change-requests", who, data=data or form(), files=files)


def account(w):
    w.db.expire_all()
    return w.db.query(EmployeeBankAccount).filter(EmployeeBankAccount.employee_id == w.employee.id).all()


def notifications(w, who, type_prefix="BANK_CHANGE"):
    w.db.expire_all()
    return (w.db.query(Notification).filter(Notification.user_id == w.users[who].id,
                                            Notification.type.like(f"{type_prefix}%")).all())


def emails(w, category=None):
    """Decision emails by default; pass category="BANK_CHANGE_SUBMITTED" for the security alerts."""
    w.db.expire_all()
    rows = w.db.query(EmailMessage).filter(EmailMessage.related_type == "bank_change").order_by(EmailMessage.id).all()
    if category is None:
        return [m for m in rows if m.category != "BANK_CHANGE_SUBMITTED"]
    return [m for m in rows if m.category == category]


# --- submission ------------------------------------------------------------------

def test_employee_submits_valid_request(w):
    resp = submit(w)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["request_no"].startswith(f"BCR-{date.today().year}-")
    assert body["status"] == "PENDING_HR"
    assert body["new_bank"]["account_number_masked"] == "XXXX5544"
    assert body["existing_bank"]["account_number_masked"] == "XXXX3333"
    assert NEW_NUMBER not in resp.text and OLD_NUMBER not in resp.text

    row = w.db.query(BankChangeRequest).one()
    assert row.employee_id == w.employee.id and row.submitted_at is not None
    assert row.proof_document_size == len(PDF) and row.proof_document_name == "cheque.pdf"
    # The requested number, the old snapshot and the document are encrypted at rest.
    raw = w.db.execute(text("select new_account_number, old_bank_details_snapshot, proof_document_data "
                            "from bank_change_requests")).one()
    assert raw[0].startswith("enc:v1:") and NEW_NUMBER not in raw[0]
    assert OLD_NUMBER not in str(raw[1]) and "enc:v1:" in str(raw[1])
    assert bytes(raw[2]).startswith(b"enc:v1:") and PDF not in bytes(raw[2])
    # Existing bank details are untouched until HR approves.
    assert [a.account_number for a in account(w)] == [OLD_NUMBER]
    assert w.db.query(AuditLog).filter(AuditLog.action == "bank_change.submit").count() == 1


@pytest.mark.parametrize("override,fragment", [
    ({"ifsc_code": "BAD123"}, "IFSC"),
    ({"confirm_account_number": "123456789012"}, "do not match"),
    ({"account_number": "12AB", "confirm_account_number": "12AB"}, "9 to 18 digits"),
    ({"account_holder_name": "R4vi $"}, "Account holder name"),
    ({"bank_name": ""}, "Bank name is required"),
    ({"document_type": "SELFIE"}, "document type"),
])
def test_invalid_fields_are_rejected(w, override, fragment):
    resp = submit(w, data=form(**override))
    assert resp.status_code == 422
    assert fragment.lower() in resp.text.lower()
    assert w.db.query(BankChangeRequest).count() == 0
    assert NEW_NUMBER not in resp.text


def test_document_is_required_typed_and_size_limited(w):
    assert submit(w, document=None).status_code == 422
    assert submit(w, document=("cheque.exe", PDF, "application/octet-stream")).status_code == 422
    assert submit(w, document=("cheque.pdf", b"not a pdf at all", "application/pdf")).status_code == 422
    assert submit(w, document=("cheque.pdf", PDF + b"0" * (5 * 1024 * 1024), "application/pdf")).status_code == 422
    assert submit(w, document=("scan.png", PNG, "image/png")).status_code == 201


def test_duplicate_pending_request_is_prevented(w):
    assert submit(w).status_code == 201
    again = submit(w, data=form(bank_name="Another Bank", account_number="123123123123",
                                confirm_account_number="123123123123"))
    assert again.status_code == 409
    assert w.db.query(BankChangeRequest).count() == 1


def test_same_details_as_current_account_are_rejected(w):
    resp = submit(w, data=form(account_number=OLD_NUMBER, confirm_account_number=OLD_NUMBER, ifsc_code="HDFC0001234"))
    assert resp.status_code == 422


def test_identity_comes_from_login_not_body(w):
    resp = submit(w, data=form(employee_id=str(w.other.id)))
    assert resp.status_code == 201
    assert w.db.query(BankChangeRequest).one().employee_id == w.employee.id


def test_my_bank_details_are_masked(w):
    body = w.call("get", f"{ME}/bank-details", "employee").json()
    assert body["has_bank_account"] and body["bank_account"]["account_number_masked"] == "XXXX3333"
    assert OLD_NUMBER not in str(body)
    submit(w)
    assert w.call("get", f"{ME}/bank-details", "employee").json()["pending_request_id"] is not None


# --- access control --------------------------------------------------------------

def test_employee_cannot_access_another_employees_request(w):
    rid = submit(w).json()["id"]
    assert w.call("get", f"{ME}/bank-change-requests/{rid}", "other").status_code == 404
    assert w.call("get", f"{ME}/bank-change-requests/{rid}/document", "other").status_code == 404
    assert w.call("get", f"{ME}/bank-change-requests", "other").json() == []
    assert len(w.call("get", f"{ME}/bank-change-requests", "employee").json()) == 1


def test_non_hr_cannot_use_hr_endpoints(w):
    rid = submit(w).json()["id"]
    for method, url in (("get", HR), ("get", f"{HR}/counts"), ("get", f"{HR}/{rid}"), ("get", f"{HR}/{rid}/document"),
                        ("post", f"{HR}/{rid}/approve"), ("post", f"{HR}/{rid}/reject")):
        assert w.call(method, url, "employee").status_code == 403, (method, url)
    assert w.call("get", HR, None, headers={"Authorization": ""}).status_code in (401, 403)
    assert w.db.query(BankChangeRequest).one().status == "PENDING_HR"
    assert [a.account_number for a in account(w)] == [OLD_NUMBER]


def test_hr_user_cannot_approve_or_reject_own_request(w):
    # An HR login linked to an employee record submits through the employee endpoints.
    w.db.add(EmployeeBankAccount(employee_id=w.hr_employee.id, bank_name="B", account_holder_name="Hema",
                                 account_number="555566667777", ifsc_code="ICIC0001111"))
    w.db.commit()
    rid = submit(w, "hr_employee", data=form(account_holder_name="Hema")).json()["id"]
    assert w.call("post", f"{HR}/{rid}/approve", "hr_employee", json={}).status_code == 403
    assert w.call("post", f"{HR}/{rid}/reject", "hr_employee", json={"remarks": "no"}).status_code == 403
    assert w.call("post", f"{HR}/{rid}/approve", None, json={}).status_code == 200


# --- HR review -------------------------------------------------------------------

def test_hr_list_detail_counts_and_document(w):
    rid = submit(w).json()["id"]
    rows = w.call("get", HR, None).json()
    assert len(rows) == 1
    row = rows[0]
    assert row["employee_name"] == "Ravi" and row["employee_code"] == "E1" and row["department"] == "Engineering"
    assert row["current_bank_name"] == "Old Bank" and row["bank_name"] == "State Bank of India"
    assert row["account_number_masked"] == "XXXX5544" and NEW_NUMBER not in str(rows)
    assert w.call("get", f"{HR}?status=APPROVED", None).json() == []
    assert w.call("get", f"{HR}?search=ravi", None).json()[0]["id"] == rid
    assert w.call("get", f"{HR}/counts", None).json() == {"total": 1, "pending": 1, "approved": 0, "rejected": 0}

    detail = w.call("get", f"{HR}/{rid}", None).json()
    assert detail["employee"]["code"] == "E1" and detail["can_decide"] is True
    assert detail["existing_bank"]["bank_name"] == "Old Bank" and detail["new_bank"]["branch_name"] == "Anna Nagar"
    assert detail["document"]["document_type_label"] == "Cancelled cheque"

    doc = w.call("get", f"{HR}/{rid}/document", None)
    assert doc.status_code == 200 and doc.content == PDF and doc.headers["content-type"] == "application/pdf"
    assert doc.headers["cache-control"] == "no-store"
    assert w.db.query(AuditLog).filter(AuditLog.action == "bank_change.view_document").count() == 1
    assert w.call("get", f"{HR}/{rid}/document", "employee").status_code == 403
    assert w.call("get", f"{HR}/9999", None).status_code == 404


def test_hr_approval_updates_existing_bank_details_automatically(w):
    rid = submit(w).json()["id"]
    resp = w.call("post", f"{HR}/{rid}/approve", None, json={"remarks": "Verified cheque"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "APPROVED" and body["hr_remarks"] == "Verified cheque"
    assert body["reviewed_at"] and body["reviewed_by_name"] == "admin"
    assert body["existing_bank"]["bank_name"] == "Old Bank" and body["existing_bank"]["account_number_masked"] == "XXXX3333"
    assert NEW_NUMBER not in resp.text and OLD_NUMBER not in resp.text

    # The existing record is updated in place; no second bank record appears.
    [acct] = account(w)
    assert (acct.bank_name, acct.account_holder_name, acct.account_number, acct.ifsc_code, acct.branch_name) == (
        "State Bank of India", "Ravi Kumar", NEW_NUMBER, "SBIN0001234", "Anna Nagar")
    assert acct.account_type == "Savings" and acct.is_primary and acct.is_active
    row = w.db.query(BankChangeRequest).one()
    assert row.status == "APPROVED" and row.reviewed_by is not None and row.reviewed_at is not None
    # The previous details are preserved, the account number still encrypted.
    assert row.old_bank_details_snapshot["bank_name"] == "Old Bank"
    assert row.old_bank_details_snapshot["account_number"].startswith("enc:v1:")
    entry = w.db.query(AuditLog).filter(AuditLog.action == "bank_change.approve").one()
    assert NEW_NUMBER not in str(entry.details) + entry.summary and OLD_NUMBER not in str(entry.details) + entry.summary
    assert entry.details["changes"]["bank_name"] == {"from": "Old Bank", "to": "State Bank of India"}
    assert entry.details["changes"]["account_number"]["to"] == "changed"
    # A reviewed request cannot be decided again.
    assert w.call("post", f"{HR}/{rid}/approve", None, json={}).status_code == 409
    assert w.call("post", f"{HR}/{rid}/reject", None, json={"remarks": "late"}).status_code == 409
    assert w.call("get", f"{ME}/bank-details", "employee").json()["bank_account"]["bank_name"] == "State Bank of India"


def test_approval_creates_the_bank_record_when_none_exists(w):
    w.db.query(EmployeeBankAccount).delete()
    w.db.commit()
    rid = submit(w).json()["id"]
    assert w.call("post", f"{HR}/{rid}/approve", None, json={}).status_code == 200
    [acct] = account(w)
    assert acct.account_number == NEW_NUMBER and acct.is_primary and acct.is_active


def test_failed_update_rolls_back_the_approval(w, monkeypatch):
    rid = submit(w).json()["id"]

    def boom(*args, **kwargs):
        raise RuntimeError("database exploded")

    monkeypatch.setattr("app.services.bank_change.workflow.audit.record", boom)
    with pytest.raises(RuntimeError):
        w.call("post", f"{HR}/{rid}/approve", None, json={})
    w.db.rollback()
    assert w.db.query(BankChangeRequest).one().status == "PENDING_HR"
    assert [a.account_number for a in account(w)] == [OLD_NUMBER]


def test_rejection_keeps_bank_details_and_requires_a_reason(w):
    rid = submit(w).json()["id"]
    assert w.call("post", f"{HR}/{rid}/reject", None, json={}).status_code == 422
    assert w.call("post", f"{HR}/{rid}/reject", None, json={"remarks": "   "}).status_code == 422
    resp = w.call("post", f"{HR}/{rid}/reject", None, json={"remarks": "Cheque is not legible"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "REJECTED" and resp.json()["hr_remarks"] == "Cheque is not legible"
    [acct] = account(w)
    assert (acct.bank_name, acct.account_number) == ("Old Bank", OLD_NUMBER)
    row = w.db.query(BankChangeRequest).one()
    assert row.reviewed_by is not None and row.reviewed_at is not None
    # A rejected request frees the employee to submit a new one.
    assert submit(w).status_code == 201


def test_request_history_remains_available(w):
    first = submit(w).json()["id"]
    w.call("post", f"{HR}/{first}/reject", None, json={"remarks": "Blurry"})
    second = submit(w).json()["id"]
    w.call("post", f"{HR}/{second}/approve", None, json={})
    history = w.call("get", f"{ME}/bank-change-requests", "employee").json()
    assert [(h["id"], h["status"]) for h in history] == [(second, "APPROVED"), (first, "REJECTED")]
    assert history[1]["hr_remarks"] == "Blurry" and history[0]["reviewed_at"]
    assert all(h["account_number_masked"] == "XXXX5544" for h in history) and NEW_NUMBER not in str(history)
    assert w.call("get", f"{HR}/counts", None).json() == {"total": 2, "pending": 0, "approved": 1, "rejected": 1}
    assert w.call("get", f"{ME}/bank-change-requests/{first}", "employee").json()["hr_remarks"] == "Blurry"


# --- notifications and email -----------------------------------------------------

def test_submission_notifies_hr(w):
    submit(w)
    hr_ids = {n.user_id for n in w.db.query(Notification).filter(Notification.type == "BANK_CHANGE_SUBMITTED")}
    assert hr_ids and w.users["employee"].id not in hr_ids


def test_submission_alerts_the_employee_on_every_address(w):
    enable_email(w.db)
    rid = submit(w).json()["id"]
    alerts = emails(w, "BANK_CHANGE_SUBMITTED")
    assert sorted(m.to_address for m in alerts) == ["ravi.personal@example.com", "ravi.work@example.com"]
    assert all(m.related_id == str(rid) for m in alerts)
    body = alerts[0].text
    assert "did not" in body and "contact HR" in body and NEW_NUMBER not in body + alerts[0].html
    assert NEW_NUMBER[-4:] in body


def test_submission_alert_ignores_the_notification_toggles(w):
    enable_email(w.db)
    settings = ensure_email_settings(w.db)
    settings.notify_request_decided = False
    if hasattr(settings, "notify_request_submitted"):
        settings.notify_request_submitted = False
    w.db.commit()
    submit(w)
    assert len(emails(w, "BANK_CHANGE_SUBMITTED")) == 2


def test_approval_creates_in_app_notification_and_email(w):
    enable_email(w.db)
    rid = submit(w).json()["id"]
    assert w.call("get", f"{API}/notifications/unread-count", "employee").json() == {"unread_count": 0}
    assert w.call("post", f"{HR}/{rid}/approve", None, json={}).status_code == 200

    [note] = notifications(w, "employee")
    assert note.type == "BANK_CHANGE_APPROVED" and note.title == "Bank Change Request Approved"
    assert note.message == ("Your bank account change request has been approved by HR. "
                            "Your bank details have been updated successfully.")
    assert note.created_at is not None and not note.is_read
    assert notifications(w, "other") == []
    assert w.call("get", f"{API}/notifications/unread-count", "employee").json() == {"unread_count": 1}
    listed = w.call("get", f"{API}/notifications", "employee").json()["items"]
    assert listed[0]["title"] == "Bank Change Request Approved"
    assert w.call("post", f"{API}/notifications/{note.id}/read", "employee").status_code == 200
    assert w.call("get", f"{API}/notifications/unread-count", "employee").json() == {"unread_count": 0}

    [mail] = emails(w)
    assert mail.to_address == "ravi.personal@example.com"
    assert mail.subject == "Your Bank Account Change Request Has Been Approved"
    assert mail.status == STATUS_QUEUED and mail.employee_id == w.employee.id
    for expected in ("Hi Ravi,", "Request Status: Approved", "Bank Name: State Bank of India",
                     "Account Number: XXXX5544", "Regards,", "HR Team"):
        assert expected in mail.text
    assert NEW_NUMBER not in mail.text + mail.html and OLD_NUMBER not in mail.text + mail.html


def test_email_falls_back_to_work_email_and_is_skipped_when_off(w):
    w.employee.personal_email = None
    w.db.commit()
    enable_email(w.db)
    rid = submit(w).json()["id"]
    w.call("post", f"{HR}/{rid}/approve", None, json={})
    assert [m.to_address for m in emails(w)] == ["ravi.work@example.com"]

    w.db.query(EmailMessage).delete()
    ensure_email_settings(w.db).enabled = False
    w.db.commit()
    rid = submit(w, data=form(account_number="123123123123", confirm_account_number="123123123123")).json()["id"]
    assert w.call("post", f"{HR}/{rid}/approve", None, json={}).status_code == 200
    assert emails(w) == []
    assert len(notifications(w, "employee")) == 2


def test_rejection_sends_email_and_in_app_notification(w):
    enable_email(w.db)
    rid = submit(w).json()["id"]
    assert w.call("post", f"{HR}/{rid}/reject", None, json={"remarks": "Account name does not match"}).status_code == 200
    [note] = notifications(w, "employee")
    assert note.type == "BANK_CHANGE_REJECTED" and note.title == "Bank Change Request Rejected"
    assert "Account name does not match" in note.message
    [mail] = emails(w)
    assert mail.to_address == "ravi.personal@example.com"
    assert mail.subject == "Your Bank Account Change Request Has Been Rejected"
    assert "Account name does not match" in mail.text and "contact HR" in mail.text
    assert NEW_NUMBER not in mail.text + mail.html


def test_email_delivery_failure_does_not_undo_the_approval(w, monkeypatch):
    enable_email(w.db)
    rid = submit(w).json()["id"]
    assert w.call("post", f"{HR}/{rid}/approve", None, json={}).status_code == 200
    w.db.query(EmailMessage).filter(EmailMessage.category == "BANK_CHANGE_SUBMITTED").delete()
    w.db.commit()

    sent = []

    def failing(settings, mime, integrations=None):
        raise smtplib.SMTPServerDisconnected("mail server is down")

    monkeypatch.setattr(outbox, "smtp_send", failing)
    stats = outbox.send_pending(w.db)
    assert stats["retry"] == 1 and stats["sent"] == 0

    [acct] = account(w)
    assert acct.account_number == NEW_NUMBER
    assert w.db.query(BankChangeRequest).one().status == "APPROVED"
    [mail] = emails(w)
    assert mail.status == STATUS_QUEUED and mail.attempts == 1 and "mail server is down" in mail.last_error
    detail = w.call("get", f"{HR}/{rid}", None).json()
    assert detail["emails"][0]["status"] == "QUEUED" and detail["emails"][0]["attempts"] == 1

    # The outbox retries once the mail server is back.
    monkeypatch.setattr(outbox, "smtp_send", lambda settings, mime, integrations=None: sent.append(mime))
    assert outbox.send_pending(w.db)["sent"] == 1
    assert emails(w)[0].status == STATUS_SENT and sent[0]["To"] == "ravi.personal@example.com"
    assert "XXXX5544" in sent[0].get_body(("plain",)).get_content()
