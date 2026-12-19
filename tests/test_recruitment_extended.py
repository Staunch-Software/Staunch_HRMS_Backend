"""Regression cases for company-configured recruitment workflows."""
import base64
from datetime import timedelta
from io import BytesIO

from openpyxl import load_workbook

from app.recruitment.common import now
from app.recruitment.records import ImportBatch, Interview
from tests.test_recruitment_flow import API, PDF, apply, company, data, make_recruitment_org, provision


def settings(client, base, **changes):
    s = data(client.get(base + "/settings"))
    payload = dict(active=True, version=s["version"], config=dict(s["config"], **changes))
    data(client.put(base + "/settings", json=payload))


def test_interview_template_and_revisions(company, client, db_session, monkeypatch):
    base, hr, mh, _, _, _, interviewer = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    job = data(client.get(base + "/settings"))["designations"][0]
    default = dict(department_id=job["department_id"], number=1, title="Generic", mode="PHONE", criteria=["Writing"])
    specific = dict(default, designation_id=job["id"], title="QA", mode="OFFICE", criteria=["Design"], rating_max=10)
    settings(client, base, rounds=[default, specific, dict(specific, number=2, title="Final")])

    def application():
        return data(client.get(base + "/applications"))[0]

    path = base + "/applications/" + str(application()["id"])
    for stage in ("SCREENING", "SHORTLISTED", "INTERVIEW"):
        data(client.post(path + "/move", json=dict(stage=stage, version=application()["version"])))
    settings(client, base, rounds=[])
    assert [r["title"] for r in application()["plan"]] == ["QA", "Final"]
    meeting = dict(title="QA", location="HQ", mode="OFFICE", round_number=1, minutes=30,
                   starts_at=(now() + timedelta(days=2)).isoformat(), interviewers=[interviewer])
    assert client.post(path + "/interviews", json=dict(meeting, title="Changed")).status_code == 409
    data(client.post(path + "/interviews", json=meeting))
    assert client.post(path + "/interviews", json=meeting).status_code == 409
    row = db_session.query(Interview).one()
    row.starts_at, row.ends_at = now() - timedelta(hours=2), now() - timedelta(hours=1)
    db_session.commit()
    url = base + "/interviews/" + str(row.id)
    data(client.post(url, json=dict(version=row.version, action="DONE")))
    score = dict(ratings={"Design": 9}, comments="Good", recommendation="Yes")
    assert client.post(url + "/feedback", headers=mh, json=dict(score, ratings={"Design": 11})).status_code == 422
    data(client.post(url + "/feedback", headers=mh, json=score))
    assert client.post(url + "/feedback", headers=mh, json=score).status_code == 409
    revision = dict(score, revision=0, reason="Corrected typo", ratings={"Design": 10})
    data(client.post(url + "/feedback", headers=mh, json=revision))
    assert client.post(url + "/feedback", headers=mh, json=revision).status_code == 409
    saved = data(client.get(base + "/interviews?mine=true", headers=mh))[0]
    assert saved["rating_max"] == 10 and saved["revisions"] == 1 and saved["own_score"]["ratings"]["Design"] == 10
    select = dict(version=application()["version"], stage="SELECTED")
    assert client.post(path + "/move", headers=hr, json=select).status_code == 409
    data(client.post(path + "/move", json=dict(select, reason="Final round waived")))
    assert client.post(url + "/feedback", headers=mh, json=dict(revision, revision=1)).status_code == 409


def test_selection_filters_and_reopening(company, client, db_session, monkeypatch, seeded_admin):
    base, hr, mh, *_ = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    dept, _, manager = make_recruitment_org(db_session, "B")
    tenant = provision(db_session, "beta", dept, manager, seeded_admin)
    other = f"{API}/{tenant.id}"
    data(client.post(other + "/candidates", json=dict(name="Other", email="other@example.invalid",
                                                     key="sample-other-key")))
    foreign = data(client.get(other + "/candidates"))[0]
    first = data(client.get(base + "/candidates"))[0]

    def target(r):
        return dict(id=r["id"], version=r["version"])

    action = dict(action="TAG", records=[target(foreign), target(first)], value="Platform")
    assert client.post(base + "/bulk/candidates", json=action, headers=mh).status_code == 403
    results = data(client.post(base + "/bulk/candidates", json=action))
    assert results[0]["status"] != "Updated" and results[1]["status"] == "Updated"
    assert not data(client.get(other + "/candidates?tag=platform"))
    assert not data(client.get(base + "/candidates?tag=Platform&experience_min=1"))
    assert len(data(client.get(base + "/candidates?tag=platform&q=platform"))) == 1
    assert data(client.post(base + "/bulk/candidates", json=action))[1]["status"] != "Updated"

    def app():
        return data(client.get(base + "/applications"))[0]

    owner = data(client.get(base + "/settings", headers=hr))["user_id"]
    batch = base + "/bulk/applications"
    data(client.post(batch, json=dict(action="ASSIGN", owner_id=owner, records=[target(app())])))
    assert len(data(client.get(base + f"/candidates?owner_id={owner}&stage=APPLIED"))) == 1
    reject = dict(action="MOVE", value="REJECTED", records=[target(app())])
    assert data(client.post(batch, json=reject))[0]["status"] != "Updated"
    assert data(client.post(batch, json=dict(reject, reason="Not available")))[0]["status"] == "Updated"
    assert app()["can_reopen"]
    url = base + f"/applications/{app()['id']}/move"
    reopen = dict(version=app()["version"], stage="REOPEN", reason="Availability updated")
    assert client.post(url, headers=hr, json=reopen).status_code == 403
    data(client.post(url, json=reopen))
    timeline = data(client.get(base + f"/candidates/{first['id']}/timeline"))
    assert {"REJECTED", "REOPENED", "TAG"} <= {e["action"] for e in timeline}
    assert app()["stage"] == "APPLIED"


def test_import_corrections_and_access(company, client, db_session, monkeypatch):
    base, hr, *_ = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    person = data(client.get(base + "/candidates"))[0]
    cid = person["id"]
    book = load_workbook(BytesIO(client.get(base + "/import/template").content))
    sheet = book.worksheets[0]
    sheet.append(["Test candidate", person["email"]])
    sheet.append(["+SUM(A1:A5)", "invalid"])
    stream = BytesIO()
    book.save(stream)
    preview = data(client.post(base + "/import/preview", files={"file": ("test.xlsx", stream.getvalue())}))
    first, second = preview["rows"]
    assert first["options"] == [cid] and second["action"] == "INVALID"
    url = base + "/import/" + preview["id"]
    assert client.get(url + "/errors", headers=hr).status_code == 404
    commit = dict(rows=[first["number"]], matches={str(first["number"]): cid})
    counts = data(client.post(url + "/commit", json=commit))
    assert counts["matched"] == 1 and counts["skipped"] == 1
    assert counts == data(client.post(url + "/commit", json=commit))
    errors = load_workbook(BytesIO(client.get(url + "/errors").content)).active
    assert errors["D2"].value == "+SUM(A1:A5)" and errors["D2"].data_type == "s"
    batch = db_session.get(ImportBatch, preview["id"])
    batch.expires_at = now() - timedelta(minutes=1)
    db_session.commit()
    assert client.get(url + "/errors").status_code == 409
    history = data(client.get(base + f"/candidates/{cid}/history"))
    linked = next(s for s in history if s["matched"])
    endpoint = base + f"/reviews/{linked['id']}/separate"
    payload = dict(candidate_id=cid, reason="Verified shared address", email="distinct@example.invalid")
    assert client.post(endpoint, json=dict(payload, email=person["email"])).status_code == 409
    data(client.post(endpoint, json=payload))
    assert client.post(endpoint, json=payload).status_code == 409
    assert len(data(client.get(base + "/candidates"))) == 2


def test_file_limits_and_preview_binding(company, client, db_session, monkeypatch):
    base, hr, *_ = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    person = data(client.get(base + "/candidates"))[0]
    settings(client, base, resume_mb=1)
    url = base + f"/files/{person['resume_id']}"
    ticket = data(client.post(url + "/ticket", json={}))
    assert client.post(url + "/preview", headers=hr, json=ticket).status_code == 403
    response = data(client.post(url + "/preview", json=ticket))
    assert base64.b64decode(response["data"]) == PDF[1]
    monkeypatch.setattr("app.recruitment.files.now", lambda: now() + timedelta(minutes=2))
    assert client.post(url + "/preview", json=ticket).status_code == 403
    big = ("big.pdf", PDF[1] + b"x" * (1024 * 1024), "application/pdf")
    path = base + f"/candidates/{person['id']}/resume"
    assert client.post(path, files={"file": big}).status_code == 422
    invalid = dict(name="Fake", email="test2@example.invalid", key="no-other-company", referral_employee_id=99999)
    assert client.post(base + "/candidates", json=invalid).status_code == 422


def test_reports_and_delegation(company, client, monkeypatch):
    base, hr, mh, path, *_ = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    apply(client, "another-unique-idempotency-key")
    review = data(client.get(base + "/reviews"))[0]
    data(client.post(base + f"/reviews/{review['id']}", json=dict(decision="LINK",
         candidate_id=review["options"][0]["id"], reason="Same contact")))
    report = base + "/reports"
    assert client.get(report, headers=mh).status_code == 403
    assert client.get(report + "?export=true", headers=hr).status_code == 403
    assert client.get(report + "?from_date=2030-01-01&to_date=2029-01-01").status_code == 422
    result = data(client.get(report + "?location=Chennai"))
    assert result["summary"]["Applications"] == 1 and result["positions"][0]["spent"] is None
    assert result["performance"][0]["submissions"] == 2
    assert not data(client.get(report + "?location=Elsewhere"))["positions"]
    revision = data(client.get(path + "/publication"))["revision"]
    charge = dict(revision=revision, amount="900", evidence="Invoice 012")
    assert client.put(path + "/spend", headers=hr, json=charge).status_code == 403
    data(client.put(path + "/spend", json=charge))
    assert client.put(path + "/spend", json=charge).status_code == 409
    vacancy = data(client.get(report))["positions"][0]
    assert float(vacancy["per_application"]) == 900 and vacancy["per_hire"] is None
    uid = data(client.get(base + "/settings", headers=hr))["user_id"]
    settings(client, base, export_users=[uid], audit_users=[uid], offer_users=[], match_users=[])
    for endpoint in ("/offers", "/reviews"):
        assert client.get(base + endpoint, headers=hr).status_code == 403
    assert client.get(base + "/audit", headers=hr).status_code == 200
    book = load_workbook(BytesIO(client.get(report + "?export=true", headers=hr).content))
    assert len(book.sheetnames) == 6 and book["Vacancies"]["J2"].value == 900


def test_verified_event_and_signals(company, client, db_session, monkeypatch):
    from app.recruitment.channels import ADAPTERS, Connection, Result, worker
    from app.recruitment.events import VerifiedApplication, reconcile_postings, sync_signals
    from app.recruitment.records import Activity, Submission
    base, hr, _, path, *_ = company
    db = db_session
    tid = int(base.split("/")[-1])
    url = "/api/v1/public/recruitment/events/LINKEDIN"
    assert client.post(url, content=b"fixture").status_code == 404
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    calls = []

    class Fake:
        signals = {"APPLIED": "received", "SCREENING": "reviewing"}
        allowed = frozenset({"PUBLISH", "APPLY", "STATUS", "RECONCILE"})
        job = "unknown"
        account = "fixture"
        consent = True

        def connection(self, tenant):
            if tenant == tid:
                return Connection("fixture", True, self.allowed, self.allowed)

        def execute(self, *args):
            return Result("SUCCESS", external_id="known")

        def verify_application(self, headers, body):
            if body == b"fixture":
                return VerifiedApplication(tenant_id=tid, account=self.account, external_job=self.job,
                    external_application="example", name="Applicant", email="example@test.invalid",
                    privacy_evidence="fixture-only", submitted_at=now(), resume=PDF[1],
                    mime=PDF[2], status_consent=self.consent)

        def send_status(self, tenant, account, ref, signal, key):
            calls.append((tenant, account, ref, signal, key))
            return Result("SUCCESS")

        def reconcile(self, *args):
            return Result("UNKNOWN")

    fake = Fake()
    monkeypatch.setitem(ADAPTERS, "LINKEDIN", fake)
    data(client.post(path + "/channel", json=dict(action="PUBLISH", channel="LINKEDIN", version=1)))
    assert worker(db)
    assert client.post(url, content=b"unsigned").status_code == 403
    fake.account = "unrelated"
    assert client.post(url, content=b"fixture").status_code == 403
    fake.account = "fixture"
    for _ in range(2):
        assert client.post(url, content=b"fixture").status_code == 409
    assert not db.query(Submission).count()
    assert db.query(Activity).filter_by(action="QUARANTINED").count() == 1
    fake.job = "known"
    for _ in range(2):
        assert data(client.post(url, content=b"fixture")) == {"received": True}
    assert db.query(Submission).count() == 1
    assert data(client.get(base + "/candidates"))[0]["resume_id"]
    for _ in range(2):
        sync_signals(db, tid)
    assert len(calls) == 1 and calls[0][:4] == (tid, "fixture", "example", "received")
    app = data(client.get(base + "/applications"))[0]
    data(client.post(base + f"/applications/{app['id']}/move", headers=hr,
                     json=dict(stage="SCREENING", version=app["version"])))
    fake.allowed = frozenset({"RECONCILE"})
    sync_signals(db, tid)
    assert len(calls) == 1
    reconcile_postings(db, tid)
    assert data(client.get(base + "/channels"))["operations"][0]["state"] == "REVIEW"


def test_deadline_preserves_active_applicants(company, client, db_session, monkeypatch):
    from app.recruitment.models import OpeningVersion
    from app.recruitment.operations import maintain
    from app.recruitment.records import Activity
    base, _, _, path, *_ = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    tid = int(base.split("/")[-1])
    version = db_session.query(OpeningVersion).one()
    version.deadline = now().date() + timedelta(days=2)
    db_session.commit()
    for _ in range(2):
        maintain(db_session, tid)
    assert db_session.query(Activity).filter_by(action="EXPIRING").count() == 1
    version.deadline = now().date() - timedelta(days=1)
    db_session.commit()
    for _ in range(2):
        maintain(db_session, tid)
    assert db_session.query(Activity).filter_by(action="APPLICATIONS_CLOSED").count() == 1
    assert data(client.get(path + "/publication"))["postings"][0]["confirmed"] == "CLOSED"
    metrics = data(client.get(base + "/dashboard"))["metrics"]
    assert metrics["Open vacancies"] == 0 and metrics["Expired vacancies"] == 1
    app = data(client.get(base + "/applications"))[0]
    data(client.post(base + f"/applications/{app['id']}/move", json=dict(stage="SCREENING", version=app["version"])))
    apply(client, "closed-after-deadline", 404)
