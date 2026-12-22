"""Resignation and exit management: submission, the strictly sequential manager
-> HR approval, ownership and manager authorisation, the exit checklist, the
relieving / experience letters and their approval chain, notifications, and the
link to the existing final settlement."""
from datetime import date, timedelta

import pytest

from app.models.employee import Employee
from app.models.notification import Notification
from app.models.org import Designation
from app.models.resignation import ResignationRequest
from app.models.user import AdminUser
from tests.leave_helpers import API, bearer, make_department, make_employee, make_user, token_for

URL = f"{API}/resignations"
ME = f"{API}/me"


class World:
    pass


@pytest.fixture()
def w(client, db_session):
    db = db_session
    world = World()
    dept = make_department(db, "ENG", name="Engineering")
    designation = Designation(name="Software Engineer", status="Active")
    db.add(designation)
    db.commit()
    world.manager = make_employee(db, "M1", "Meera", department=dept)
    world.manager.work_email = "meera@example.com"
    world.employee = make_employee(db, "E1", "Ravi", manager=world.manager, department=dept, joined=date(2020, 1, 1))
    world.employee.designation_id = designation.id
    world.other_manager = make_employee(db, "M2", "Omar", department=dept)
    world.other = make_employee(db, "E2", "Other", manager=world.other_manager, department=dept)
    world.loner = make_employee(db, "E3", "Loner", department=dept)
    db.commit()
    world.users = {}
    for key, emp in (("manager", world.manager), ("employee", world.employee), ("other_manager", world.other_manager),
                     ("other", world.other), ("loner", world.loner)):
        world.users[key] = make_user(db, f"u_{key}", emp)
    world.hr2 = make_user(db, "hr2", None, role="HR")
    world.tokens = {key: token_for(client, f"u_{key}") for key in world.users}
    world.tokens["hr2"] = token_for(client, "hr2")
    world.client = client
    world.db = db
    world.lwd = (date.today() + timedelta(days=30)).isoformat()

    def call(method, url, who, **kwargs):
        # who=None keeps the client's default login (the seeded HR admin).
        if who:
            kwargs["headers"] = bearer(world.tokens[who])
        return getattr(client, method)(url, **kwargs)

    world.call = call
    return world


def submit(w, who="employee", **extra):
    body = {"proposed_last_working_day": w.lwd, "reason": "Better opportunity", "comments": "Thank you", **extra}
    return w.call("post", f"{ME}/resignations", who, json=body)


def to_hr_approved(w, rid):
    assert w.call("post", f"{ME}/team/resignations/{rid}/approve", "manager", json={"remarks": "ok"}).status_code == 200
    resp = w.call("post", f"{URL}/{rid}/approve", None, json={"remarks": "approved", "notice_period_days": 30})
    assert resp.status_code == 200, resp.text
    return resp.json()


def complete_items(w, rid):
    detail = w.call("get", f"{URL}/{rid}", None).json()
    for item in detail["exit_items"]:
        resp = w.call("put", f"{URL}/{rid}/exit-items/{item['id']}", None, json={"status": "COMPLETED"})
        assert resp.status_code == 200, resp.text
    return resp.json()


def notifications(w, who, type_prefix="RESIGNATION"):
    return (w.db.query(Notification).filter(Notification.user_id == w.users[who].id,
                                            Notification.type.like(f"{type_prefix}%")).all())


# --- submission ------------------------------------------------------------------

def test_submit_creates_request_and_notifies_manager_and_hr(w):
    resp = submit(w)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["request_no"].startswith(f"RES-{date.today().year}-")
    assert body["status"] == "PENDING_MANAGER" and body["manager"]["status"] == "PENDING"
    assert body["employee"]["code"] == "E1" and body["employee"]["designation"] == "Software Engineer"
    assert body["employee"]["reporting_manager_name"] == "Meera"
    assert [s["key"] for s in body["stages"]][:3] == ["submitted", "manager_approval", "hr_approval"]
    assert body["stages"][0]["status"] == "COMPLETED" and body["stages"][1]["status"] == "WAITING"
    assert body["stages"][2]["status"] == "NOT_STARTED" and len(body["stages"]) == 12
    assert len(notifications(w, "manager")) == 1
    hr_ids = [u.id for u in w.db.query(AdminUser).filter(AdminUser.role == "HR")]
    assert w.db.query(Notification).filter(Notification.user_id.in_(hr_ids),
                                           Notification.type == "RESIGNATION_SUBMITTED").count() == len(hr_ids)
    assert notifications(w, "employee") == []


def test_submit_validation_and_single_open_request(w):
    assert submit(w, reason="  ").status_code == 422
    past = (date.today() - timedelta(days=1)).isoformat()
    assert submit(w, proposed_last_working_day=past).status_code == 422
    assert submit(w).status_code == 201
    assert submit(w).status_code == 409


def test_identity_comes_from_the_login_not_the_body(w):
    resp = submit(w, employee_id=w.other.id, manager_id=w.other_manager.id)
    assert resp.status_code == 201
    assert resp.json()["employee"]["id"] == w.employee.id
    assert w.db.query(ResignationRequest).one().manager_id == w.manager.id


def test_hr_user_without_employee_link_cannot_use_employee_endpoints(w):
    assert w.call("get", f"{ME}/resignations", "hr2").status_code == 403
    assert w.call("get", URL, "employee").status_code == 403


# --- sequential approval ---------------------------------------------------------

def test_hr_cannot_approve_before_manager_then_full_approval(w):
    rid = submit(w).json()["id"]
    blocked = w.call("post", f"{URL}/{rid}/approve", None, json={})
    assert blocked.status_code == 409 and "manager" in blocked.json()["detail"]
    assert w.call("post", f"{URL}/{rid}/reject", None, json={"remarks": "no"}).status_code == 409

    approved = w.call("post", f"{ME}/team/resignations/{rid}/approve", "manager", json={"remarks": "Fine by me"})
    assert approved.status_code == 200 and approved.json()["status"] == "PENDING_HR"
    assert approved.json()["manager"]["remarks"] == "Fine by me"
    assert len(notifications(w, "employee")) == 1  # manager approved

    detail = w.call("post", f"{URL}/{rid}/approve", None, json={"remarks": "Welcome", "notice_period_days": 30}).json()
    assert detail["status"] == "HR_APPROVED" and detail["confirmed_last_working_day"] == w.lwd
    assert detail["notice_period_days"] == 30 and detail["hr"]["status"] == "APPROVED"
    assert len(detail["exit_items"]) >= 4
    states = {s["key"]: s["status"] for s in detail["stages"]}
    assert states["hr_approval"] == "COMPLETED" and states["notice_period"] == "ACTIVE"
    assert states["handover"] == "WAITING" and states["documents_published"] == "NOT_STARTED"

    w.db.refresh(w.employee)
    assert w.employee.notice_start_date == date.today()
    assert w.employee.status == "Active" and w.users["employee"].is_active  # access is not cut on approval
    assert len(notifications(w, "employee")) == 2 and len(notifications(w, "manager")) == 2


def test_manager_rejection_needs_remarks_and_stops_the_workflow(w):
    rid = submit(w).json()["id"]
    url = f"{ME}/team/resignations/{rid}/reject"
    assert w.call("post", url, "manager", json={}).status_code == 422
    assert w.call("post", url, "manager", json={"remarks": "  "}).status_code == 422
    rejected = w.call("post", url, "manager", json={"remarks": "Critical project"})
    assert rejected.status_code == 200 and rejected.json()["status"] == "REJECTED_BY_MANAGER"
    assert rejected.json()["stages"][1]["status"] == "REJECTED"
    assert rejected.json()["stages"][1]["remarks"] == "Critical project"
    assert w.call("post", f"{URL}/{rid}/approve", None, json={}).status_code == 409
    assert w.call("post", f"{ME}/team/resignations/{rid}/approve", "manager", json={}).status_code == 409
    assert len(notifications(w, "employee")) == 1
    assert submit(w).status_code == 201  # can resubmit after a rejection


def test_hr_rejection_needs_remarks_and_notifies_employee_and_manager(w):
    rid = submit(w).json()["id"]
    w.call("post", f"{ME}/team/resignations/{rid}/approve", "manager", json={})
    assert w.call("post", f"{URL}/{rid}/reject", None, json={}).status_code == 422
    rejected = w.call("post", f"{URL}/{rid}/reject", None, json={"remarks": "Policy"})
    assert rejected.status_code == 200 and rejected.json()["status"] == "REJECTED_BY_HR"
    types = {n.type for n in notifications(w, "employee")} | {n.type for n in notifications(w, "manager")}
    assert "RESIGNATION_HR_REJECTED" in types


def test_employee_without_reporting_manager_goes_straight_to_hr(w):
    resp = submit(w, "loner")
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "PENDING_HR" and body["manager"]["status"] == "SKIPPED"
    assert body["stages"][1]["status"] == "SKIPPED"
    assert w.call("post", f"{URL}/{body['id']}/approve", None, json={}).status_code == 200


def test_hr_cannot_approve_own_resignation(w, client, db_session):
    hr_emp = make_employee(db_session, "H1", "Hira")
    make_user(db_session, "hr_emp", hr_emp, role="HR")
    w.tokens["hr_emp"] = token_for(client, "hr_emp")
    rid = w.call("post", f"{ME}/resignations", "hr_emp",
                 json={"proposed_last_working_day": w.lwd, "reason": "Moving"}).json()["id"]
    resp = w.call("post", f"{URL}/{rid}/approve", "hr_emp", json={})
    assert resp.status_code == 403


def test_withdraw_only_while_pending(w):
    rid = submit(w).json()["id"]
    assert w.call("post", f"{ME}/resignations/{rid}/withdraw", "other", json={}).status_code == 404
    done = w.call("post", f"{ME}/resignations/{rid}/withdraw", "employee", json={"remarks": "Changed my mind"})
    assert done.status_code == 200 and done.json()["status"] == "WITHDRAWN"
    assert w.call("post", f"{ME}/team/resignations/{rid}/approve", "manager", json={}).status_code == 409
    rid2 = submit(w).json()["id"]
    to_hr_approved(w, rid2)
    assert w.call("post", f"{ME}/resignations/{rid2}/withdraw", "employee", json={}).status_code == 409


# --- ownership and authorisation ---------------------------------------------------

def test_employees_and_managers_see_only_their_own_scope(w):
    rid = submit(w).json()["id"]
    assert w.call("get", f"{ME}/resignations/{rid}", "other").status_code == 404
    assert w.call("get", f"{ME}/resignations", "other").json() == []
    assert [r["id"] for r in w.call("get", f"{ME}/resignations", "employee").json()] == [rid]
    assert w.call("get", f"{ME}/team/resignations/{rid}", "other_manager").status_code == 404
    assert w.call("post", f"{ME}/team/resignations/{rid}/approve", "other_manager", json={}).status_code == 404
    assert w.call("post", f"{ME}/team/resignations/{rid}/approve", "other", json={}).status_code == 404
    assert w.call("get", f"{ME}/team/resignations", "other_manager").json() == []
    team = w.call("get", f"{ME}/team/resignations", "manager").json()
    assert [r["id"] for r in team] == [rid] and team[0]["needs_my_action"] is True
    # The employee cannot use the manager endpoints on their own request.
    assert w.call("post", f"{ME}/team/resignations/{rid}/approve", "employee", json={}).status_code == 404


def test_hr_views_and_counts_cover_all_requests(w):
    first = submit(w).json()["id"]
    submit(w, "other")
    all_rows = w.call("get", URL, None).json()
    assert len(all_rows) == 2
    assert len(w.call("get", f"{URL}?view=pending_manager", None).json()) == 2
    assert [r["id"] for r in w.call("get", f"{URL}?search=Ravi", None).json()] == [first]
    assert w.call("get", f"{URL}?view=bogus", None).status_code == 400
    counts = w.call("get", f"{URL}/counts", None).json()
    assert counts["all"] == 2 and counts["pending_manager"] == 2 and counts["pending_hr"] == 0


# --- notice, checklist -------------------------------------------------------------

def test_exit_details_and_checklist_management(w):
    rid = submit(w).json()["id"]
    assert w.call("put", f"{URL}/{rid}/exit-details", None, json={"notice_period_days": 10}).status_code == 409
    to_hr_approved(w, rid)
    new_lwd = (date.today() + timedelta(days=20)).isoformat()
    updated = w.call("put", f"{URL}/{rid}/exit-details", None,
                     json={"confirmed_last_working_day": new_lwd, "notice_period_days": 20})
    assert updated.status_code == 200 and updated.json()["confirmed_last_working_day"] == new_lwd
    assert w.call("put", f"{URL}/{rid}/exit-details", None,
                  json={"confirmed_last_working_day": "2000-01-01"}).status_code == 422

    added = w.call("post", f"{URL}/{rid}/exit-items", None,
                   json={"category": "ASSET", "title": "Return phone", "responsible_name": "IT desk"})
    assert added.status_code == 201
    item = added.json()["exit_items"][-1]
    assert item["status"] == "PENDING"
    assert w.call("post", f"{URL}/{rid}/exit-items", None, json={"category": "NOPE", "title": "x"}).status_code == 422
    done = w.call("put", f"{URL}/{rid}/exit-items/{item['id']}", None, json={"status": "WAIVED", "remarks": "n/a"})
    assert {i["id"]: i["status"] for i in done.json()["exit_items"]}[item["id"]] == "WAIVED"
    removed = w.call("delete", f"{URL}/{rid}/exit-items/{item['id']}", None)
    assert item["id"] not in [i["id"] for i in removed.json()["exit_items"]]


def test_employee_view_hides_hr_internals(w):
    rid = submit(w).json()["id"]
    to_hr_approved(w, rid)
    detail = w.call("get", f"{ME}/resignations/{rid}", "employee").json()
    assert detail["actions"] == {"can_withdraw": False}
    assert detail["documents"] == [] and detail["exit_blockers"] == []
    assert all(not e["event"].startswith("EXIT_ITEM") for e in detail["events"])


# --- letters -----------------------------------------------------------------------

def generate_both(w, rid):
    for doc_type in ("RELIEVING", "EXPERIENCE"):
        resp = w.call("post", f"{URL}/{rid}/documents", None, json={
            "doc_type": doc_type, "fields": {"signatory_name": "A. Rao", "signatory_designation": "HR Head"}})
        assert resp.status_code == 201, resp.text
    return resp.json()


def test_documents_need_exit_conditions_and_both_letters(w):
    rid = submit(w).json()["id"]
    to_hr_approved(w, rid)
    early = w.call("post", f"{URL}/{rid}/documents", None, json={"doc_type": "RELIEVING"})
    assert early.status_code == 409 and "checklist" in early.json()["detail"]
    complete_items(w, rid)
    assert w.call("post", f"{URL}/{rid}/documents", None, json={"doc_type": "BOGUS"}).status_code == 422
    assert w.call("post", f"{URL}/{rid}/documents", None, json={"doc_type": "RELIEVING"}).status_code == 201
    assert w.call("post", f"{URL}/{rid}/documents/send-for-approval", None).status_code == 409  # experience missing


def test_document_approval_chain_and_employee_download(w):
    rid = submit(w).json()["id"]
    to_hr_approved(w, rid)
    complete_items(w, rid)
    detail = generate_both(w, rid)
    docs = {d["doc_type"]: d for d in detail["documents"]}
    assert docs["RELIEVING"]["status"] == "DRAFT" and docs["RELIEVING"]["data"]["employee_code"] == "E1"
    assert docs["EXPERIENCE"]["data"]["designation"] == "Software Engineer"
    assert docs["RELIEVING"]["fields"]["signatory_name"] == "A. Rao"

    pdf = w.call("post", f"{URL}/{rid}/documents/preview", None, json={"doc_type": "EXPERIENCE", "fields": {}})
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    edited = w.call("put", f"{URL}/{rid}/documents/{docs['RELIEVING']['id']}", None,
                    json={"fields": {"signatory_name": "B. Iyer", "additional_text": "Thanks for your service."}})
    assert edited.status_code == 200

    # Drafts and unapproved letters are invisible and undownloadable for the employee and the manager.
    emp_url = f"{ME}/resignations/{rid}/documents/{docs['RELIEVING']['id']}/download"
    assert w.call("get", f"{ME}/resignations/{rid}", "employee").json()["documents"] == []
    assert w.call("get", emp_url, "employee").status_code == 404
    assert w.call("get", f"{ME}/team/resignations/{rid}", "manager").json()["documents"] == []

    # HR cannot publish before the manager approves.
    assert w.call("post", f"{URL}/{rid}/documents/{docs['RELIEVING']['id']}/publish", None, json={}).status_code == 409
    sent = w.call("post", f"{URL}/{rid}/documents/send-for-approval", None)
    assert sent.status_code == 200
    assert {d["status"] for d in sent.json()["documents"]} == {"PENDING_MANAGER"}
    assert any(n.type == "RESIGNATION_DOCS_SENT" for n in notifications(w, "manager"))
    assert w.call("get", emp_url, "employee").status_code == 404

    mgr_docs = w.call("get", f"{ME}/team/resignations/{rid}", "manager").json()["documents"]
    assert len(mgr_docs) == 2
    preview = w.call("get", f"{ME}/team/resignations/{rid}/documents/{mgr_docs[0]['id']}/preview", "manager")
    assert preview.status_code == 200 and preview.content.startswith(b"%PDF")
    assert w.call("get", f"{ME}/team/resignations/{rid}/documents/{mgr_docs[0]['id']}/preview",
                  "other_manager").status_code == 404
    for doc in mgr_docs:
        resp = w.call("post", f"{ME}/team/resignations/{rid}/documents/{doc['id']}/approve", "manager",
                      json={"remarks": "Looks right"})
        assert resp.status_code == 200, resp.text
    assert {d["status"] for d in resp.json()["documents"]} == {"PENDING_HR"}
    assert w.call("get", emp_url, "employee").status_code == 404

    first, second = docs["RELIEVING"]["id"], docs["EXPERIENCE"]["id"]
    assert w.call("post", f"{URL}/{rid}/documents/{first}/publish", None, json={"remarks": "ok"}).status_code == 200
    assert not any(n.type == "RESIGNATION_DOCS_PUBLISHED" for n in notifications(w, "employee"))
    final = w.call("post", f"{URL}/{rid}/documents/{second}/publish", None, json={})
    assert final.status_code == 200
    assert any(n.type == "RESIGNATION_DOCS_PUBLISHED" for n in notifications(w, "employee"))
    assert any(n.type == "RESIGNATION_DOCS_PUBLISHED" for n in notifications(w, "manager"))

    mine = w.call("get", f"{ME}/resignations/{rid}", "employee").json()
    assert {d["doc_type"] for d in mine["documents"]} == {"RELIEVING", "EXPERIENCE"}
    assert all(d["can_download"] for d in mine["documents"]) and mine["documents_published"] is True
    got = w.call("get", emp_url, "employee")
    assert got.status_code == 200 and got.content.startswith(b"%PDF")
    assert "attachment" in got.headers["content-disposition"]
    # Nobody else can fetch the letter.
    assert w.call("get", emp_url, "other").status_code == 404
    assert w.call("get", emp_url, "manager").status_code == 404
    history = final.json()["documents"][0]["approvals"]
    assert [a["stage"] for a in history] == ["SUBMIT", "MANAGER", "HR"] or len(history) >= 3


def test_manager_rejection_returns_letter_to_hr_for_regeneration(w):
    rid = submit(w).json()["id"]
    to_hr_approved(w, rid)
    complete_items(w, rid)
    detail = generate_both(w, rid)
    w.call("post", f"{URL}/{rid}/documents/send-for-approval", None)
    target = detail["documents"][0]["id"]
    url = f"{ME}/team/resignations/{rid}/documents/{target}/reject"
    assert w.call("post", url, "manager", json={}).status_code == 422
    rejected = w.call("post", url, "manager", json={"remarks": "Wrong designation"})
    assert rejected.status_code == 200
    assert {d["id"]: d["status"] for d in rejected.json()["documents"]}[target] == "REJECTED_BY_MANAGER"
    assert any(n.type == "RESIGNATION_DOC_DECISION" for n in notifications(w, "employee"))

    again = w.call("post", f"{URL}/{rid}/documents", None, json={"doc_type": detail["documents"][0]["doc_type"]})
    assert again.status_code == 201
    versions = [(d["doc_type"], d["version"], d["status"]) for d in again.json()["documents"]]
    assert (detail["documents"][0]["doc_type"], 2, "DRAFT") in versions
    assert (detail["documents"][0]["doc_type"], 1, "SUPERSEDED") in versions


def test_hr_final_rejection_returns_for_correction(w):
    rid = submit(w).json()["id"]
    to_hr_approved(w, rid)
    complete_items(w, rid)
    docs = generate_both(w, rid)["documents"]
    w.call("post", f"{URL}/{rid}/documents/send-for-approval", None)
    for doc in docs:
        w.call("post", f"{ME}/team/resignations/{rid}/documents/{doc['id']}/approve", "manager", json={})
    url = f"{URL}/{rid}/documents/{docs[0]['id']}/reject"
    assert w.call("post", url, None, json={}).status_code == 422
    rejected = w.call("post", url, None, json={"remarks": "Fix the date"})
    assert {d["id"]: d["status"] for d in rejected.json()["documents"]}[docs[0]["id"]] == "REJECTED_BY_HR"
    edited = w.call("put", f"{URL}/{rid}/documents/{docs[0]['id']}", None, json={"fields": {"letter_date": w.lwd}})
    assert edited.status_code == 200
    assert {d["id"]: d["status"] for d in edited.json()["documents"]}[docs[0]["id"]] == "DRAFT"


def test_letters_skip_manager_when_there_is_no_manager(w):
    rid = submit(w, "loner").json()["id"]
    w.call("post", f"{URL}/{rid}/approve", None, json={})
    complete_items(w, rid)
    generate_both(w, rid)
    sent = w.call("post", f"{URL}/{rid}/documents/send-for-approval", None)
    assert {d["status"] for d in sent.json()["documents"]} == {"PENDING_HR"}


# --- final settlement integration and exit completion -------------------------------

def test_settlement_defaults_guard_and_exit_completion(w):
    rid = submit(w).json()["id"]
    detail = to_hr_approved(w, rid)
    defaults = w.call("get", f"{API}/final-settlements/employee-defaults/{w.employee.id}", None).json()
    assert defaults["resignation"]["id"] == rid
    assert defaults["resignation"]["last_working_day"] == detail["confirmed_last_working_day"]
    assert defaults["resignation"]["notice_period_days"] == 30

    created = w.call("post", f"{API}/final-settlements", None, json={
        "employee_id": w.employee.id, "resignation_date": date.today().isoformat(),
        "last_working_day": w.lwd, "notice_period_days": 30, "monthly_basic_da_override": 26000,
        "monthly_gross_override": 39000})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    states = {s["key"]: s["status"] for s in w.call("get", f"{URL}/{rid}", None).json()["stages"]}
    assert states["final_settlement"] == "ACTIVE"
    assert w.call("get", f"{URL}/{rid}", None).json()["final_settlement"]["id"] == sid

    # The settlement cannot be approved (it deactivates the login) before the letters are published.
    blocked = w.call("post", f"{API}/final-settlements/{sid}/approve", None)
    assert blocked.status_code == 409 and "letters" in blocked.json()["detail"]

    complete_items(w, rid)
    docs = generate_both(w, rid)["documents"]
    w.call("post", f"{URL}/{rid}/documents/send-for-approval", None)
    for doc in docs:
        w.call("post", f"{ME}/team/resignations/{rid}/documents/{doc['id']}/approve", "manager", json={})
        w.call("post", f"{URL}/{rid}/documents/{doc['id']}/publish", None, json={})

    early = w.call("post", f"{URL}/{rid}/complete-exit", None, json={})
    assert early.status_code == 409 and "settlement" in early.json()["detail"]
    assert w.call("get", f"{URL}/{rid}", None).json()["actions"]["can_complete_exit"] is False

    assert w.call("post", f"{API}/final-settlements/{sid}/approve", None).status_code == 200
    ready = w.call("get", f"{URL}/{rid}", None).json()
    assert ready["exit_blockers"] == [] and ready["actions"]["can_complete_exit"] is True
    assert {s["key"]: s["status"] for s in ready["stages"]}["exit_completed"] == "WAITING"

    done = w.call("post", f"{URL}/{rid}/complete-exit", None, json={"remarks": "All clear"})
    assert done.status_code == 200 and done.json()["status"] == "EXIT_COMPLETED"
    assert all(s["status"] in ("COMPLETED", "SKIPPED") for s in done.json()["stages"])
    assert any(n.type == "RESIGNATION_EXIT_COMPLETED" for n in notifications(w, "employee"))
    assert any(n.type == "RESIGNATION_EXIT_COMPLETED" for n in notifications(w, "manager"))
    assert w.call("post", f"{URL}/{rid}/complete-exit", None, json={}).status_code == 409


# --- notifications -------------------------------------------------------------------

def test_notifications_have_links_unread_state_and_no_duplicates(w):
    rid = submit(w).json()["id"]
    note = notifications(w, "manager")[0]
    assert note.link == f"/portal/team-resignations/{rid}" and note.is_read is False and note.created_at
    listed = w.call("get", f"{API}/notifications", "manager").json()
    assert listed["unread_count"] == 1
    from app.services.resignation import notify

    resignation = w.db.get(ResignationRequest, rid)
    notify.submitted(w.db, resignation, w.users["employee"])
    w.db.commit()
    assert len(notifications(w, "manager")) == 1  # the same event is not notified twice


def test_email_failure_never_drops_the_in_app_notification(w, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("smtp is down")

    monkeypatch.setattr("app.services.resignation.notify.queue_for_users", boom)
    resp = submit(w)
    assert resp.status_code == 201
    assert len(notifications(w, "manager")) == 1


def test_emails_are_queued_and_a_failed_send_keeps_notifications(w, monkeypatch):
    from app.models.email import EmailMessage
    from app.services.email import outbox
    from app.services.email.settings import ensure_email_settings

    settings = ensure_email_settings(w.db)
    settings.enabled, settings.host, settings.from_address = True, "smtp.example.com", "hr@example.com"
    w.db.commit()
    rid = submit(w).json()["id"]
    queued = w.db.query(EmailMessage).filter(EmailMessage.to_address == "meera@example.com").all()
    assert len(queued) == 1 and queued[0].category == "RESIGNATION_SUBMITTED"

    def refuse(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(outbox, "smtp_send", refuse)
    stats = outbox.send_pending(w.db)
    assert stats["sent"] == 0
    assert len(notifications(w, "manager")) == 1
    assert w.call("get", f"{ME}/team/resignations/{rid}", "manager").status_code == 200


def test_auth_me_reports_direct_reports(w):
    assert w.call("get", f"{API}/auth/me", "manager").json()["has_direct_reports"] is True
    assert w.call("get", f"{API}/auth/me", "employee").json()["has_direct_reports"] is False
    employee = w.db.get(Employee, w.employee.id)
    assert employee.reporting_manager_id == w.manager.id


# --- published letters emailed as PDF attachments -----------------------------------

class SmtpSink:
    """A real SMTP server on localhost that keeps every message it receives."""

    def __init__(self):
        import socket
        import threading

        self.messages: list[tuple[str, bytes]] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        import threading

        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn):
        f = conn.makefile("rwb")

        def say(line):
            f.write(line.encode() + b"\r\n")
            f.flush()

        say("220 sink ready")
        recipient, data = "", b""
        while True:
            line = f.readline()
            if not line:
                break
            cmd = line.decode(errors="replace").strip()
            upper = cmd.upper()
            if upper.startswith("EHLO") or upper.startswith("HELO"):
                say("250 sink")
            elif upper.startswith("RCPT TO:"):
                recipient = cmd[8:].strip().strip("<>")
                say("250 ok")
            elif upper == "DATA":
                say("354 go")
                chunks = []
                while True:
                    row = f.readline()
                    if row in (b".\r\n", b""):
                        break
                    chunks.append(row[1:] if row.startswith(b"..") else row)
                self.messages.append((recipient, b"".join(chunks)))
                say("250 queued")
            elif upper == "QUIT":
                say("221 bye")
                break
            else:
                say("250 ok")
        conn.close()

    def close(self):
        self.sock.close()


@pytest.fixture()
def sink(w, monkeypatch):
    from app.core.config import settings as app_settings
    from app.models.email import SECURITY_NONE
    from app.services.email.settings import ensure_email_settings

    monkeypatch.setattr(app_settings, "EMAIL_SMTP_AUTH_MODE", "PASSWORD")
    server = SmtpSink()
    settings = ensure_email_settings(w.db)
    settings.enabled, settings.host, settings.port = True, "127.0.0.1", server.port
    settings.security, settings.from_address = SECURITY_NONE, "hr@example.com"
    settings.notify_request_submitted = settings.notify_request_decided = False  # only the letter emails remain
    w.db.commit()
    w.employee.work_email = "ravi@example.com"
    w.other.work_email = "other@example.com"
    w.db.commit()
    yield server
    server.close()


def publish_letters(w, who, manager, order=("RELIEVING", "EXPERIENCE")):
    """Takes the employee's resignation to both letters published; returns {doc_type: (rid, doc id)}."""
    rid = w.call("post", f"{ME}/resignations", who, json={
        "proposed_last_working_day": w.lwd, "reason": "Better opportunity"}).json()["id"]
    assert w.call("post", f"{ME}/team/resignations/{rid}/approve", manager, json={}).status_code == 200
    assert w.call("post", f"{URL}/{rid}/approve", None, json={"notice_period_days": 30}).status_code == 200
    complete_items(w, rid)
    docs = {d["doc_type"]: d["id"] for d in generate_both(w, rid)["documents"]}
    assert w.call("post", f"{URL}/{rid}/documents/send-for-approval", None).status_code == 200
    for doc_id in docs.values():
        assert w.call("post", f"{ME}/team/resignations/{rid}/documents/{doc_id}/approve", manager,
                      json={}).status_code == 200
    return rid, docs


def parse(raw: bytes):
    from email import message_from_bytes, policy

    return message_from_bytes(raw, policy=policy.default)


def test_published_letters_are_emailed_to_the_right_employee_as_pdf_attachments(w, sink):
    from app.models.email import EmailMessage
    from app.services.email import outbox
    from pypdf import PdfReader
    import io

    rid, docs = publish_letters(w, "employee", "manager")
    rid2, docs2 = publish_letters(w, "other", "other_manager")
    assert w.db.query(EmailMessage).count() == 0  # nothing is emailed before publishing

    # A. relieving letter published -> one email with that letter.
    pub = w.call("post", f"{URL}/{rid}/documents/{docs['RELIEVING']}/publish", None, json={})
    assert pub.status_code == 200
    relieving = next(d for d in pub.json()["documents"] if d["id"] == docs["RELIEVING"])
    assert relieving["email_status"] == "QUEUED" and relieving["email_to"] == "ravi@example.com"
    assert w.db.query(EmailMessage).count() == 1
    assert outbox.send_pending(w.db)["sent"] == 1
    assert [rcpt for rcpt, _ in sink.messages] == ["ravi@example.com"]

    # Repeating the publish neither succeeds nor sends again.
    assert w.call("post", f"{URL}/{rid}/documents/{docs['RELIEVING']}/publish", None, json={}).status_code == 409
    assert w.call("post", f"{URL}/{rid}/documents/{docs['RELIEVING']}/send-email", None).status_code == 409
    assert w.db.query(EmailMessage).count() == 1 and outbox.send_pending(w.db)["sent"] == 0

    # B. experience letter published -> its own email.
    assert w.call("post", f"{URL}/{rid}/documents/{docs['EXPERIENCE']}/publish", None, json={}).status_code == 200
    # E. another employee's publish goes only to that employee.
    for kind in ("RELIEVING", "EXPERIENCE"):
        assert w.call("post", f"{URL}/{rid2}/documents/{docs2[kind]}/publish", None, json={}).status_code == 200
    assert outbox.send_pending(w.db)["sent"] == 3
    assert sorted(rcpt for rcpt, _ in sink.messages) == [
        "other@example.com", "other@example.com", "ravi@example.com", "ravi@example.com"]

    got = {}
    for rcpt, raw in sink.messages:
        mime = parse(raw)
        pdfs = [p for p in mime.iter_attachments()]
        assert len(pdfs) == 1 and pdfs[0].get_content_type() == "application/pdf"
        assert mime["To"] == rcpt
        got[(rcpt, pdfs[0].get_filename())] = (mime, pdfs[0].get_content())
    assert set(got) == {("ravi@example.com", "Relieving_Letter_E1.pdf"), ("ravi@example.com", "Experience_Letter_E1.pdf"),
                        ("other@example.com", "Relieving_Letter_E2.pdf"), ("other@example.com", "Experience_Letter_E2.pdf")}

    mime, pdf = got[("ravi@example.com", "Relieving_Letter_E1.pdf")]
    assert mime["Subject"] == "Your Relieving Letter \u2013 Ravi"
    assert mime.get_body(("plain",)).get_content().strip().replace("\r\n", "\n") == (
        "Dear Ravi,\n\nYour relieving letter has been successfully published by the HR team.\n\n"
        "Please find your relieving letter attached to this email as a PDF document. You can download and save it "
        "for your records.\n\nRegards,\nHR Team")
    experience_mime, experience_pdf = got[("ravi@example.com", "Experience_Letter_E1.pdf")]
    assert experience_mime["Subject"] == "Your Experience Letter \u2013 Ravi"
    assert "experience letter has been successfully published" in experience_mime.get_body(("plain",)).get_content()

    # C. the attachment is byte-for-byte the published document, opens, and names its own employee only.
    for key, token, own, foreign in ((("ravi@example.com", "Relieving_Letter_E1.pdf"), "employee", "Ravi", "Other"),
                                     (("other@example.com", "Relieving_Letter_E2.pdf"), "other", "Other", "Ravi")):
        doc_id, request_id = (docs["RELIEVING"], rid) if token == "employee" else (docs2["RELIEVING"], rid2)
        stored = w.call("get", f"{ME}/resignations/{request_id}/documents/{doc_id}/download", token)
        assert stored.status_code == 200 and got[key][1] == stored.content
        text = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(got[key][1])).pages)
        assert own in text and foreign not in text
    assert PdfReader(io.BytesIO(experience_pdf)).pages


def test_letter_email_without_address_or_while_email_is_off_keeps_the_letter_published(w, sink):
    from app.models.email import EmailMessage
    from app.services.email import outbox
    from app.services.email.settings import ensure_email_settings

    w.employee.work_email = None
    w.employee.personal_email = "  "
    w.db.commit()
    rid, docs = publish_letters(w, "employee", "manager")
    pub = w.call("post", f"{URL}/{rid}/documents/{docs['RELIEVING']}/publish", None, json={})
    assert pub.status_code == 200
    doc = next(d for d in pub.json()["documents"] if d["id"] == docs["RELIEVING"])
    assert doc["status"] == "PUBLISHED" and doc["email_status"] == "NOT_SENT" and doc["can_send_email"] is True
    assert w.db.query(EmailMessage).count() == 0
    # The employee can still download it from the portal.
    assert w.call("get", f"{ME}/resignations/{rid}/documents/{docs['RELIEVING']}/download", "employee").status_code == 200
    fix = f"{URL}/{rid}/documents/{docs['RELIEVING']}/send-email"
    assert w.call("post", fix, None).status_code == 409  # still no address

    # The Employee Master Card gets an address -> HR sends it; a second click cannot duplicate it.
    w.employee.personal_email = "ravi.home@example.com"
    w.db.commit()
    ok = w.call("post", fix, None)
    assert ok.status_code == 200
    assert next(d for d in ok.json()["documents"] if d["id"] == docs["RELIEVING"])["email_status"] == "QUEUED"
    assert w.call("post", fix, None).status_code == 409
    assert outbox.send_pending(w.db)["sent"] == 1 and sink.messages[0][0] == "ravi.home@example.com"

    # Email switched off at publish time: the letter is published, nothing queued, HR can send later.
    ensure_email_settings(w.db).enabled = False
    w.db.commit()
    off = w.call("post", f"{URL}/{rid}/documents/{docs['EXPERIENCE']}/publish", None, json={})
    assert off.status_code == 200
    assert w.db.query(EmailMessage).filter(EmailMessage.category == "RESIGNATION_LETTER").count() == 1


def test_failed_letter_email_is_retried_without_duplicating_or_unpublishing(w, sink, monkeypatch):
    from app.models.email import STATUS_FAILED, EmailMessage
    from app.services.email import outbox

    rid, docs = publish_letters(w, "employee", "manager")
    doc_id = docs["EXPERIENCE"]
    assert w.call("post", f"{URL}/{rid}/documents/{doc_id}/publish", None, json={}).status_code == 200
    real = outbox.smtp_send

    def refuse(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(outbox, "smtp_send", refuse)
    for _ in range(3):
        outbox.send_pending(w.db)
    message = w.db.query(EmailMessage).one()
    assert message.status == STATUS_FAILED and "connection refused" in message.last_error
    detail = w.call("get", f"{URL}/{rid}", None).json()
    doc = next(d for d in detail["documents"] if d["id"] == doc_id)
    assert doc["status"] == "PUBLISHED" and doc["email_status"] == "FAILED" and doc["can_send_email"] is True

    monkeypatch.setattr(outbox, "smtp_send", real)
    assert w.call("post", f"{URL}/{rid}/documents/{doc_id}/send-email", None).status_code == 200
    assert w.db.query(EmailMessage).count() == 1  # the failed message was re-queued, not duplicated
    assert outbox.send_pending(w.db)["sent"] == 1
    assert len(sink.messages) == 1 and parse(sink.messages[0][1])["Subject"].startswith("Your Experience Letter")


def test_only_published_letters_can_be_emailed(w, sink):
    rid, docs = publish_letters(w, "employee", "manager")
    assert w.call("post", f"{URL}/{rid}/documents/{docs['RELIEVING']}/send-email", None).status_code == 409
    assert w.call("post", f"{URL}/{rid}/documents/{docs['RELIEVING']}/send-email", "employee").status_code in (401, 403)
    assert sink.messages == []


def test_hr_cannot_run_the_exit_of_their_own_resignation(w, client, db_session):
    hr_emp = make_employee(db_session, "H2", "Hema")
    make_user(db_session, "hr_self", hr_emp, role="HR")
    w.tokens["hr_self"] = token_for(client, "hr_self")
    rid = w.call("post", f"{ME}/resignations", "hr_self",
                 json={"proposed_last_working_day": w.lwd, "reason": "Moving"}).json()["id"]
    assert w.call("post", f"{URL}/{rid}/approve", "hr2", json={"notice_period_days": 30}).status_code == 200

    mine = w.call("get", f"{URL}/{rid}", "hr_self").json()
    assert not any(mine["actions"][key] for key in (
        "can_edit_exit_details", "can_manage_exit_items", "can_generate_documents", "can_complete_exit"))
    item_id = mine["exit_items"][0]["id"]
    for method, path, body in (
        ("put", "exit-details", {"notice_period_days": 1}),
        ("post", "exit-items", {"category": "ASSET", "title": "Laptop"}),
        ("put", f"exit-items/{item_id}", {"status": "COMPLETED"}),
        ("delete", f"exit-items/{item_id}", None),
        ("post", "documents", {"doc_type": "RELIEVING", "fields": {}}),
        ("post", "complete-exit", {}),
    ):
        kwargs = {} if body is None else {"json": body}
        resp = w.call(method, f"{URL}/{rid}/{path}", "hr_self", **kwargs)
        assert resp.status_code == 403, (path, resp.text)
        assert "your own resignation" in resp.json()["detail"]
    assert w.call("put", f"{URL}/{rid}/exit-items/{item_id}", "hr2",
                  json={"status": "COMPLETED"}).status_code == 200


def test_exit_completes_without_a_settlement_when_payroll_is_off(w, monkeypatch):
    from app.core import tenancy

    monkeypatch.setattr(tenancy, "module_enabled", lambda name: name != "payroll")
    rid, docs = publish_letters(w, "employee", "manager")
    for doc_id in docs.values():
        assert w.call("post", f"{URL}/{rid}/documents/{doc_id}/publish", None, json={}).status_code == 200
    ready = w.call("get", f"{URL}/{rid}", None).json()
    assert ready["exit_blockers"] == []
    assert ready["actions"]["can_start_settlement"] is False and ready["actions"]["can_complete_exit"] is True
    assert "final_settlement" not in {s["key"] for s in ready["stages"]}
    done = w.call("post", f"{URL}/{rid}/complete-exit", None, json={})
    assert done.status_code == 200 and done.json()["status"] == "EXIT_COMPLETED"
