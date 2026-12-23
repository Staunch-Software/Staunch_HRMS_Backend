import json
import re
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models.employee import Employee, EmployeeBankAccount
from app.models.org import WorkLocation
from app.models.pay_group import EmployeePayProfile
from app.models.statutory import EmployeeTaxDeclaration
from app.recruitment.records import Candidate, Dispatch, Document, Submission
from tests.test_recruitment import (API, bearer, data, make_recruitment_org, make_user,
                                    opening_values, provision, request_values, token_for)

PUBLIC = "/api/v1/public/careers/alpha/jobs"
PORTAL = "/api/v1/public/prejoin"
PDF = ("test.pdf", b"%PDF-1.5 test", "application/pdf")


@pytest.fixture
def company(client, db_session, seeded_admin):
    db = db_session
    dept, designation, manager = make_recruitment_org(db, "A")
    recruiter = make_user(db, "rec.recruiter", role="HR")
    tenant = provision(db, "alpha", dept, manager, seeded_admin, recruiter=recruiter)
    mh = bearer(token_for(client, manager.username))
    hr = bearer(token_for(client, recruiter.username))
    base = f"{API}/{tenant.id}"
    location = WorkLocation(name="Chennai", state_code="TN")
    db.add(location)
    db.commit()
    group_id = data(client.post("/api/v1/pay-groups", json={"code": "REC_TEST", "name": "Recruitment",
        "definition": {"standard_days": 26, "lines": [
            {"code": "BASIC", "name": "Basic", "kind": "EARNING", "formula": "MONTHLY_SALARY"}]}}), 201)["id"]
    config = dict(active=True, version=0, config=dict(privacy="Recruitment notice", locations=[location.id],
                                                  pay_groups=[group_id], documents=["Bank proof"]))
    data(client.put(base + "/settings", json=config))
    row = data(client.post(base + "/requests", json=request_values(dept, designation), headers=mh), 201)
    path = base + f"/requests/{row['id']}"
    row = data(client.post(path + "/submit", json={"version": row["version"]}, headers=mh))
    row = data(client.post(path + "/decision", json={"version": row["version"], "decision": "APPROVED"}))
    job = data(client.post(base + "/openings", headers=hr, json=dict(opening_values(row), visibility="PUBLIC")), 201)
    publication = base + f"/openings/{job['id']}"
    assert data(client.get(PUBLIC))["items"] == []
    for action in ("SUBMIT", "APPROVE", "OPEN"):
        version = data(client.get(publication + "/publication"))["revision"]
        data(client.post(publication + "/lifecycle", json=dict(revision=version, action=action),
                         headers=hr if action != "APPROVE" else {}))
    assert len(data(client.get(PUBLIC))["items"]) == 1
    return base, hr, mh, publication, group_id, location.id, manager.id


def apply(client, key="sample-idempotency-01", expected=200):
    payload = dict(consent=True, key=key, version=1, notice=1,
                   person=dict(name="Test Candidate", email="test@example.invalid", mobile="9876543210"))
    return data(client.post(PUBLIC + "/qa-engineer/apply", files={"resume": PDF},
                            data={"payload": json.dumps(payload)}), expected)


def test_publication(company, client, db_session, monkeypatch):
    base, hr, mh, path, *_ = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "QUARANTINE")
    apply(client)
    apply(client)
    assert db_session.query(Submission).count() == 1
    assert db_session.query(Candidate).count() == 1
    assert db_session.query(Dispatch).count() == 1
    assert client.get(base + "/files/1").status_code == 409
    apply(client, "another-unique-idempotency-key")
    assert db_session.query(Candidate).count() == 1
    assert len(data(client.get(base + "/applications"))) == 1
    assert client.get(base + "/applications", headers=mh).status_code == 403
    overview = data(client.get(base + "/dashboard"))
    assert len(overview["pipeline"]) == 1
    assert overview["pipeline"][0]["stages"] == {"APPLIED": 1}
    assert overview["upcoming"] == []
    assert client.get(base + "/dashboard", headers=mh).status_code == 403
    candidates = data(client.get(base + "/manager-applications", headers=mh))
    assert len(candidates) == 1 and set(candidates[0]) == {"candidate","vacancy","stage","feedback","id"}
    for action in ("PAUSE", "REOPEN", "CLOSE"):
        revision = data(client.get(path + "/publication"))["revision"]
        data(client.post(path + "/lifecycle", json=dict(revision=revision, action=action, reason="Test")))
        assert len(data(client.get(PUBLIC))["items"]) == int(action == "REOPEN")
    apply(client, "another-idempotency-03", 404)


def accept_offer(company, client, before_accept=None, response="ACCEPT"):
    base, hr, _, _, group_id, location_id, _ = company
    app = data(client.get(base + "/applications"))[0]
    endpoint = base + f"/applications/{app['id']}"
    from app.recruitment.common import now
    today = now().date().isoformat()
    offer = dict(version=app["version"], pay_group_id=group_id, location_id=location_id, annual_ctc=600,
                 profile={"monthly_salary": 50}, joining_date=today, expires_on=today)
    preview = data(client.post(endpoint + "/offer-preview", headers=hr, json=offer))
    assert preview["breakup"]["annual_cost"] == "600.00"
    data(client.post(endpoint + "/offers", headers=hr, json=offer))
    for action in ("SUBMIT", "APPROVE", "SEND", response):
        if action is None:
            break
        if action == "ACCEPT" and before_accept:
            before_accept()
        row = data(client.get(base + "/offers"))[0]
        msg = dict(version=row["version"], action=action, reason="Signed response", verified_email="test@example.invalid")
        target = base + f"/offers/{row['id']}"
        if action == "APPROVE":
            assert client.post(target, json=msg, headers=hr).status_code == 403
        data(client.post(target, json=msg, headers={} if action == "APPROVE" else hr))
    assert client.get(target + "/letter").content.startswith(b"%PDF")
    return target, offer


def test_join(company, client, db_session, monkeypatch):
    base, hr, mh, path, group_id, location_id, manager_id = company
    db = db_session
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    from tests.leave_helpers import seed_types
    from app.models.leave import LeaveLedger, LeaveType
    if not db.query(LeaveType).count():
        seed_types(db)
    casual = db.query(LeaveType).filter_by(code="CL").one()
    casual.is_active, casual.is_paid = True, True
    casual.credit_mode, casual.annual_entitlement = "YEARLY_UPFRONT", 12
    db.commit()
    complete_interviews(company, client, db)
    from tests.test_recruitment_extended import settings
    settings(client, base, optional_documents=["Reference letter"])
    target, offer = accept_offer(company, client)
    settings(client, base, optional_documents=["Certificate"])
    today = offer["joining_date"]
    def mail():
        return json.loads(db.scalars(select(Dispatch).order_by(Dispatch.id.desc())).first().payload)["body"]
    def login(token):
        data(client.post(PORTAL + "/otp", json={"token": token}))
        assert client.post(PORTAL + "/otp", json={"token": token}).status_code == 429
        msg = dict(token=token, code=re.search(r"\d{6}", mail()).group())
        session = data(client.post(PORTAL + "/verify", json=msg))
        assert client.post(PORTAL + "/verify", json=msg).status_code == 401
        return {"X-Prejoin-Session": session["session"]}
    session = login(mail().split("#")[1])
    me = PORTAL + "/me"
    def own():
        return data(client.get(me, headers=session))
    row = own()
    record = base + f"/prejoin/{row['id']}"
    def review(action, item=""):
        version = data(client.get(record))["version"]
        data(client.post(record + "/review", json=dict(version=version, action=action, item=item, reason="Reviewed")))
    review("RESEND")
    assert client.get(me, headers=session).status_code == 401
    token = mail().split("#")[1]
    data(client.post(PORTAL + "/otp", json={"token": token}))
    code = re.search(r"\d{6}", mail()).group()
    wrong = "000001" if code == "000000" else "000000"
    for _ in range(5):
        assert client.post(PORTAL + "/verify", json=dict(token=token, code=wrong)).status_code == 401
    assert client.post(PORTAL + "/verify", json=dict(token=token, code=code)).status_code == 401
    review("RESEND")
    session = login(mail().split("#")[1])
    values = dict(pan_number="TESTX1234A", first_name="Test", date_of_birth="1995-01-01", mobile_number="9876543210", address_line1="Lane",
                  city="Chennai", state="Tamil Nadu", country="IN", postal_code="600001", bank_name="Test",
                  account_holder_name="Test", account_number="12345678", ifsc_code="ABCD0123456",
                  previous_employer_income="10000", previous_employer_tds="500")
    def save(submit):
        return client.put(me, headers=session, json=dict(version=own()["version"], values=values, submit=submit, consent=True))
    def attach():
        data(client.post(me + "/files", params={"field": "Bank proof", "version": own()["version"]},
                         headers=session, files={"file": PDF}))
    for field in ("pan_number", "aadhaar_number", "ifsc_code"):
        bad = client.put(me, headers=session, json=dict(version=own()["version"], values={field: "invalid"}))
        assert bad.status_code == 422
    assert own()["optional_documents"] == ["Reference letter"]
    from app.recruitment.records import Activity
    assisted = dict(version=own()["version"], values=values)
    assert client.put(record, json=assisted).status_code == 422
    consent = "Verbal consent recorded"
    data(client.put(record, json=dict(assisted, evidence=consent)))
    audit = db.query(Activity).filter_by(kind="prejoin", action="DRAFT").order_by(Activity.id.desc()).first()
    assert audit.actor_id and audit.reason == consent
    data(save(False))
    attach()
    data(save(True))
    assert save(True).status_code == 409
    # A return can occur before the other sections have been checked.
    review("RETURNED", "Bank proof")
    values["city"] = "Othercity"
    assert save(False).status_code == 409
    values["city"] = "Chennai"
    attach()
    data(save(False))
    assert own()["status"] == "RETURNED"
    values["city"] = "Othercity"
    assert save(False).status_code == 409
    values["city"] = "Chennai"
    data(save(True))
    for key in row["fields"]:
        review("VERIFIED", key)
    review("RETURNED", "Bank proof")
    values["first_name"] = "Altered"
    assert save(False).status_code == 409
    values["first_name"] = "Test"
    attach()
    data(save(True))
    review("VERIFIED", "Bank proof")
    assert own()["status"] == "VERIFIED"
    from app.models.user import AdminUser
    manager = db.get(AdminUser, manager_id).employee
    manager.pan_number = values["pan_number"]
    db.commit()
    blocked = client.get(record + "/preview")
    assert blocked.status_code == 409
    assert blocked.json()["validation_errors"][0]["field"] == "employee.pan_number"
    manager.pan_number = None
    # PAN and Aadhaar match any employee, outside Recruitment's departments too,
    # ignoring case and spacing.
    outsider = Employee(employee_code="OUT1", first_name="Other", pan_number="testx 1234a",
                        aadhaar_number=None, status="Inactive")
    db.add(outsider)
    db.commit()
    blocked = client.get(record + "/preview")
    assert blocked.status_code == 409
    assert blocked.json()["validation_errors"][0]["field"] == "employee.pan_number"
    db.delete(outsider)
    db.commit()
    verified = data(client.get(record + "/preview"))
    assert verified["values"] == values and verified["documents"] == ["Bank proof"]
    assert verified["mapping"]["employee.city"]["value"] == "Chennai"
    assert verified["mapping"]["bank.account_number"]["source"] == "Verified bank details"
    duplicate = client.get(record + "/preview", params={"employee_code": manager.employee_code})
    assert duplicate.status_code == 409
    assert duplicate.json()["validation_errors"][0]["field"] == "employee.employee_code"
    custom = data(client.get(record + "/preview", params={"employee_code":"HR999"}))
    assert custom["employee_code"] == "HR999" and custom["mapping"]["employee.employee_code"]["source"] == "HR"
    payload = dict(version=verified["version"], confirmed=True, joining_date=today, employee_code="HR999")
    with monkeypatch.context() as errors:
        def fail(*args, **kwargs):
            raise RuntimeError("leave failure")
        errors.setattr("app.recruitment.joining.credit_year", fail)
        with pytest.raises(RuntimeError, match="leave failure"):
            client.post(record + "/join", json=payload)
        db.rollback()
        assert not db.scalar(select(Employee).where(Employee.personal_email == "test@example.invalid"))
    result = data(client.post(record + "/join", json=payload))
    assert data(client.post(record + "/join", json=payload)) == result
    assert client.get(me, headers=session).status_code == 401
    employee_id = result["employee_id"]
    assert db.get(Employee, employee_id).employee_code == "HR999"
    assert db.query(LeaveLedger).filter_by(employee_id=employee_id).count() > 0
    assert db.query(EmployeeBankAccount).filter_by(employee_id=employee_id).count() == 1
    assert db.query(Document).filter_by(employee_id=employee_id).count() == 1
    assert db.query(EmployeeTaxDeclaration).filter_by(employee_id=employee_id).one().previous_employer_tds == 500
    assert not data(client.get(PUBLIC))["items"]
    assert not db.query(EmployeePayProfile).filter_by(employee_id=employee_id).count()
    from app.services.payroll_engine.pay_group_runner import resolve_pay_group_scope
    from types import SimpleNamespace
    hire_date = date.fromisoformat(today)
    run = SimpleNamespace(pay_group_id=group_id, period_start=hire_date, period_end=hire_date)
    assert not resolve_pay_group_scope(db, run)
    from app.services.payroll_engine.engine import _resolve_employee_scope
    legacy = SimpleNamespace(pay_group_id=None, pay_schedule=None, period_start=hire_date, period_end=hire_date)
    assert db.get(Employee, employee_id).pay_setup_pending
    assert employee_id not in [e.id for e in _resolve_employee_scope(db, legacy)]
    assert employee_id in data(client.get(base + "/dashboard"))["pending"]
    pay = dict(effective_from=today, pay_group_id=group_id, profile=offer["profile"])
    changed = dict(pay, profile={"monthly_salary": 51})
    assert data(client.post(record + "/pay-preview", json=changed))["changed"]
    assert client.post(record + "/pay", json=changed).status_code == 409
    assert client.post(record + "/pay", json=dict(pay, effective_from=(hire_date - timedelta(days=1)).isoformat())).status_code == 409
    data(client.post(record + "/pay", json=pay))
    assert db.query(EmployeePayProfile).filter_by(employee_id=employee_id).count() == 1
    assert [e.id for e, _ in resolve_pay_group_scope(db, run)] == [employee_id]
    db.expire_all()
    assert not db.get(Employee, employee_id).pay_setup_pending
    assert employee_id in [e.id for e in _resolve_employee_scope(db, legacy)]
    assert employee_id not in data(client.get(base + "/dashboard"))["pending"]
    from calendar import monthrange
    from app.db.seed.statutory_seed import seed_tds
    from app.models.pay_schedule import PaySchedule
    seed_tds(db)
    start = hire_date.replace(day=1)
    end = start.replace(day=monthrange(start.year, start.month)[1]).isoformat()
    schedule = PaySchedule(schedule_name="Recruitment preview", pay_frequency="Monthly",
                           payment_day_rule={"type": "LastDayOfMonth"}, holiday_adjustment="Before",
                           is_active=True, applies_to=None)
    db.add(schedule)
    db.commit()
    preview_id = data(client.post("/api/v1/payroll-runs", json=dict(pay_schedule_id=schedule.id,
                      pay_group_id=group_id, period_start=start.isoformat(), period_end=end, pay_date=end)), 201)["id"]
    run_path = f"/api/v1/payroll-runs/{preview_id}"
    data(client.post(run_path + "/calculate"))
    [line] = data(client.get(run_path + "/line-items"))
    assert line["employee_id"] == employee_id and line["gross_earnings"] == 50
    assert client.get(target + "/letter").content.startswith(b"%PDF")


def complete_interviews(company, client, db):
    from app.recruitment.common import now
    from app.recruitment.operations import maintain
    from app.recruitment.records import Interview, Activity
    base, hr, mh, path, group, loc, manager_id = company
    for stage in ("SCREENING", "SHORTLISTED", "INTERVIEW"):
        app = data(client.get(base + "/applications"))[0]
        endpoint = base + f"/applications/{app['id']}"
        data(client.post(endpoint + "/move", json=dict(version=app["version"], stage=stage)))
    for i in range(2):
        day = now() + timedelta(days=1+i)
        schedule = dict(starts_at=day.isoformat(), minutes=40, mode="OFFICE", location="HQ")
        data(client.post(endpoint + "/interviews", json=dict(schedule,title=f"Round {i+1}",interviewers=[manager_id])))
        record = data(client.get(base + "/interviews", headers=mh))[0]
        assert not set(record) & {"salary", "email", "phone", "offer"}
        assert not data(client.get(base + "/interviews?mine=true", headers=hr))
        target = base + f"/interviews/{record['id']}"
        data(client.post(target, json=dict(version=record["version"], action="RESCHEDULED", schedule=schedule)))
        row = db.get(Interview, record["id"])
        row.starts_at, row.ends_at = now()-timedelta(hours=26), now()-timedelta(hours=25)
        db.commit()
        data(client.post(target, json=dict(version=row.version,action="DONE")))
        maintain(db, int(base.split("/")[-1]))
        maintain(db, int(base.split("/")[-1]))
        assert not db.query(Activity).filter(Activity.action.like("FEEDBACK_REMINDER%")).count()
        score = dict(ratings={k: 4 for k in record["criteria"]},comments="Test feedback",recommendation="Yes")
        assert client.post(target + "/feedback", json=score, headers=hr).status_code == 404
        data(client.post(target + "/feedback", json=score, headers=mh))
    app = data(client.get(base + "/applications"))[0]
    data(client.post(endpoint + "/move", headers=hr, json=dict(version=app["version"], stage="SELECTED")))


def test_interviews(company, client, db_session, monkeypatch, seeded_admin):
    base, hr, mh, path, group, loc, manager_id = company
    db = db_session
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    complete_interviews(company, client, db)
    dept, _, manager = make_recruitment_org(db, "B")
    tenant = provision(db, "beta", dept, manager, seeded_admin)
    other = f"{API}/{tenant.id}"
    assert not data(client.get(other + "/applications"))
    assert not data(client.get(other + "/interviews"))
    assert client.get(other + "/files/1").status_code == 404
    assert client.get(other + "/candidates/1/history").status_code == 404
    assert client.get(other + "/dashboard", headers=hr).status_code == 404


def test_offer_revision_expiry_and_reminders(company, client, db_session, monkeypatch):
    from app.recruitment.operations import maintain
    from app.recruitment.records import Offer, Activity
    db = db_session
    base = company[0]
    tid = int(base.split("/")[-1])
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    complete_interviews(company, client, db)

    def reminders():
        maintain(db, tid)
        maintain(db, tid)
        assert db.query(Activity).filter_by(action="EXPIRY_REMINDER").count() == 1

    original, _ = accept_offer(company, client, response="NEGOTIATE")
    old_pdf = client.get(original + "/letter").content
    target, _ = accept_offer(company, client, before_accept=reminders)
    assert original != target and client.get(original + "/letter").content == old_pdf
    assert db.query(Offer).filter_by(revision=1).one().status == "SUPERSEDED"
    assert [r["revision"] for r in data(client.get(base + "/offers"))] == [2, 1]
    prejoin = data(client.get(base + "/prejoin"))[0]
    review = base + f"/prejoin/{prejoin['id']}/review"
    maintain(db, tid)
    maintain(db, tid)
    assert db.query(Activity).filter_by(action="JOIN_REMINDER").count() == 1
    data(client.post(review, json=dict(version=prejoin["version"], action="NO_SHOW", reason="Absent")))
    assert data(client.get(base + "/dashboard"))["metrics"]["Positions filled"] == 0
    assert db.query(Offer).filter_by(status="NO_SHOW").count() == 1
    from app.recruitment.common import resolve_email
    from app.models.email import EmailMessage
    for message in db.query(EmailMessage).filter_by(related_type="rec_dispatch"):
        dispatch = db.get(Dispatch, int(message.related_id))
        if dispatch and json.loads(dispatch.payload).get("guard"):
            assert resolve_email(db, message) is None


def test_decline_and_expiry(company, client, db_session, monkeypatch):
    from app.recruitment.common import now
    from app.recruitment.operations import maintain
    from app.recruitment.records import Offer
    db = db_session
    base = company[0]
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    complete_interviews(company, client, db)

    target, _ = accept_offer(company, client, response=None)
    row = db.query(Offer).filter_by(status="SENT").one()
    row.expires_on = now().date() - timedelta(days=1)
    db.commit()
    assert client.post(target, json=dict(version=row.version, action="ACCEPT", reason="Out of time")).status_code == 409
    maintain(db, int(base.split("/")[-1]))
    assert row.status == "EXPIRED"
    accept_offer(company, client, response="DECLINE")
    assert db.query(Offer).filter_by(status="DECLINED").count() == 1
    assert not data(client.get(base + "/prejoin"))


def test_import_and_retention(company, client, db_session):
    from io import BytesIO
    from openpyxl import load_workbook
    from app.recruitment.common import now
    from app.recruitment.operations import maintain
    from app.recruitment.records import CompanySettings
    base, hr, mh, *_ = company
    db = db_session
    book = load_workbook(BytesIO(client.get(base + "/import/template").content))
    sheet = book.worksheets[0]
    for i in range(10):
        sheet.append(["Person " + str(i), f"demo{i%9}@example.invalid"])
    sheet.append(["Invalid", "malformed"])
    stream = BytesIO()
    book.save(stream)
    batch = data(client.post(base + "/import/preview", files={"file": ("test.xlsx",stream.getvalue())}))
    assert not db.query(Candidate).count()
    assert batch["rows"][9]["action"] == "REVIEW"
    assert batch["rows"][10]["action"] == "INVALID"
    for attempt in range(2):
        counts = data(client.post(base + "/import/" + batch["id"] + "/commit",
                                  json={"rows":[r["number"] for r in batch["rows"]]}))
        assert (counts["created"],counts["review"],counts["skipped"]) == (9,1,1)
    assert db.query(Candidate).count() == 9
    tenant_id = int(base.split("/")[-1])
    config = db.get(CompanySettings, tenant_id)
    config.config = dict(config.config, retention_days=5)
    db.commit()
    data(client.post(base + "/candidates/2/hold", json=dict(hold=True,reason="Test hold")))
    for row in [*db.query(Candidate), *db.query(Submission)]:
        row.updated_at = now() - timedelta(days=10)
    db.commit()
    maintain(db, tenant_id)
    assert db.get(Candidate,2).name == "Person 1"
    assert not db.get(Candidate,3).email
    assert db.get(Candidate,3).erased


def test_careers_host_and_sitemap(company, client, db_session, monkeypatch, tmp_path):
    from app.core.config import settings
    from app.recruitment.common import now
    from app.recruitment.records import CompanySettings
    index = tmp_path / "index.html"
    index.write_text('<head><title>Payroll</title></head><body><div id="root"></div></body>')
    monkeypatch.setattr(settings, "RECRUITMENT_WEB_INDEX", str(index))
    monkeypatch.setattr(settings, "APP_BASE_URL", "https://testserver")
    path = "/careers/alpha/qa-engineer"
    page = client.get(path)
    assert page.status_code == 200 and "JobPosting" in page.text and "QA Engineer" in page.text
    assert path in client.get("/careers/alpha/sitemap.xml").text
    host = {"host":"jobs.example.invalid"}
    assert client.get(path, headers=host).status_code == 404
    config = db_session.get(CompanySettings, 1)
    config.domain = host["host"]
    config.verified_until = now() + timedelta(days=1)
    db_session.commit()
    assert client.get(path, headers=host).status_code == 200
    assert data(client.get("/api/v1/public/careers/domain", headers=host))["slug"] == "alpha"
    config.verified_until = now() - timedelta(minutes=1)
    db_session.commit()
    assert client.get(path, headers=host).status_code == 404


def test_channel_queue(company, client, db_session, monkeypatch):
    from app.recruitment.channels import Result, Connection, ADAPTERS, worker
    from app.recruitment.common import now
    from app.recruitment.records import BoardOperation
    base, hr, mh, path, *_ = company
    db = db_session
    operation = dict(action="PUBLISH",channel="LINKEDIN",version=1)
    assert client.post(path + "/channel",json=operation).status_code == 409
    data(client.post(path + "/share", json={"action":"LINK","channel":"NAUKRI"}))
    calls = []
    class TestAdapter:
        def connection(self, tid):
            return Connection("test-tenant",True,frozenset(["PUBLISH"]),frozenset())
        def execute(self, tid, account, action, key, opening, version, external):
            calls.append(key)
            if len(calls) == 1:
                return Result("RATE_LIMIT", retry_after=300)
            raise TimeoutError()
        def reconcile(self, tid, account, key, external):
            assert key == calls[0]
            return Result("SUCCESS",external_id="test-only")
    monkeypatch.setitem(ADAPTERS, "LINKEDIN", TestAdapter())
    assert client.post(path + "/channel",json=operation).status_code == 409
    operation["authorize_charge"] = True
    assert client.post(path + "/channel",json=operation,headers=hr).status_code == 403
    for _ in range(2):
        data(client.post(path + "/channel",json=operation))
    assert db.query(BoardOperation).count() == 1
    for state in ("RETRY","CHECK","DONE"):
        assert worker(db)
        record = db.query(BoardOperation).one()
        assert record.state == state
        if state == "RETRY":
            from app.recruitment.common import utc
            assert utc(record.next_at) > now()+timedelta(seconds=298)
        record.next_at = now()-timedelta(seconds=1)
        db.commit()
    assert len(calls) == 2 and len(set(calls)) == 1
    assert not worker(db)
    statuses = data(client.get(path + "/publication"))["postings"]
    assert {p["channel"]:p["confirmed"] for p in statuses} == {
        "CAREERS":"LIVE","LINKEDIN":"LIVE","NAUKRI":"LINK_ONLY"}


def test_apply_revisions_and_mail(company, db_session, client, monkeypatch):
    from app.recruitment.common import resolve_email
    from app.models.email import EmailMessage
    base, hr, mh, path, *_ = company
    db = db_session
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    message = db.query(EmailMessage).filter_by(related_type="rec_dispatch").one()
    assert message.to_address == "private@recruitment.invalid"
    outgoing, attachment = resolve_email(db, message)
    assert outgoing.to_address == "test@example.invalid" and attachment is None
    old = data(client.get(path))
    from app.recruitment.schemas import OpeningValues
    payload = {k:old[k] for k in OpeningValues.model_fields}
    payload.update(title="Revised vacancy",revision=data(client.get(path+"/publication"))["revision"],
                   questions=[dict(label="Available?",type="boolean",required=True)])
    data(client.put(path+"/version",json=payload,headers=hr))
    for action in ("SUBMIT","APPROVE"):
        assert data(client.get(PUBLIC))["items"][0]["title"] == old["title"]
        rev = data(client.get(path+"/publication"))["revision"]
        data(client.post(path+"/lifecycle",json=dict(action=action,revision=rev),headers=hr if action=="SUBMIT" else {}))
    assert data(client.get(PUBLIC))["items"][0]["title"] == "Revised vacancy"
    apply(client, "stale-application-key",409)
