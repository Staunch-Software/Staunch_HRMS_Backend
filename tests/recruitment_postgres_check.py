"""Run explicitly against a disposable, migrated local PostgreSQL database."""
import argparse
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url


def last_position(db, app, client, base):
    """Prepare two verified synthetic records for the one remaining position of this requisition."""
    from app.models.employee import Employee
    from app.recruitment.intake import Entry, assign_person
    from app.recruitment.models import Opening
    from app.recruitment.records import Application, Candidate, Document, Offer, Prejoin, Publication

    from app.recruitment.prejoin import scoped
    tid = int(base.rsplit("/", 1)[-1])
    first, template, joined, _ = db.execute(scoped(tid).where(Prejoin.employee_id.is_not(None))).one()
    original = db.get(Opening, joined.opening_id)
    proof = db.query(Document).filter_by(employee_id=first.employee_id, field="Bank proof").one()
    job = Opening(tenant_id=original.tenant_id, request_id=original.request_id,
                  request_revision=original.request_revision, assigned_recruiter_id=original.assigned_recruiter_id,
                  slug="last-position", status="OPEN", target_count=1)
    db.add(job)
    db.flush()
    db.add(Publication(opening_id=job.id, maker_id=template.maker_id, approved_version=1))
    competitors = []
    for i in (1, 2):
        entry = Entry(name=f"Racer {i}", mobile=f"998877665{i}", email=f"racer{i}@example.invalid")
        person = Candidate(tenant_id=job.tenant_id)
        assign_person(person, entry)
        db.add(person)
        db.flush()
        application = Application(tenant_id=job.tenant_id, candidate_id=person.id, opening_id=job.id,
                                  stage="PREJOIN", first_source="Fixture", owner_id=template.maker_id, pipeline=[])
        db.add(application)
        db.flush()
        snapshot = dict(json.loads(template.snapshot), candidate=entry.name)
        offer = Offer(application_id=application.id, revision=1, maker_id=template.maker_id,
                      approver_id=template.approver_id, status="ACCEPTED", pay_group_id=template.pay_group_id,
                      annual_ctc=template.annual_ctc, joining_date=first.planned_date, expires_on=template.expires_on,
                      snapshot=json.dumps(snapshot))
        db.add(offer)
        db.flush()
        values = dict(json.loads(first.draft), first_name=f"Racer {i}", mobile_number=f"998877665{i}",
                      pan_number=f"TESTX123{i}Z", account_number=f"1357913{i}")
        row = Prejoin(offer_id=offer.id, status="VERIFIED", notice=first.notice, consent_at=first.consent_at,
                      email_key=person.email_key, planned_date=first.planned_date, checklist=first.checklist,
                      optional_documents=first.optional_documents,
                      draft=json.dumps(values), reviews=first.reviews)
        db.add(row)
        db.flush()
        db.add(Document(tenant_id=job.tenant_id, prejoin_id=row.id, field=proof.field, mime=proof.mime,
                        digest=proof.digest, content=proof.content, status="CLEAN"))
        competitors.append((base + f"/prejoin/{row.id}", dict(version=row.version, confirmed=True,
                            joining_date=row.planned_date.isoformat())))
    db.commit()
    for endpoint, _ in competitors:
        preview = client.get(endpoint + "/preview")
        assert preview.status_code == 200 and preview.json()["remaining"] == 1, preview.status_code
    barrier = Barrier(2)

    def submit(pair):
        path, payload = pair
        with TestClient(app) as worker:
            barrier.wait(timeout=30)
            return worker.post(path + "/join", headers=dict(client.headers), json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, competitors))
    assert sorted(r.status_code for r in responses) == [200, 409], [r.status_code for r in responses]
    loser = next(r for r in responses if r.status_code == 409)
    assert loser.json()["detail"] == "No open position remains."
    db.expire_all()
    assert job.status == "FILLED" and job.filled_count == job.target_count == 1
    assert db.query(Employee).filter(Employee.personal_email.in_(["racer1@example.invalid", "racer2@example.invalid"])).count() == 1
    print("Two verified applicants competed for one position. One joined and the other received a capacity conflict.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--capacity", action="store_true")
    args = parser.parse_args()
    url = make_url(os.environ["DATABASE_URL"])
    if (url.get_backend_name() != "postgresql" or url.host != "127.0.0.1"
            or url.username != "recruitment_test" or not re.fullmatch("rec_check_[a-f0-9]+", url.database or "")
            or url.query):
        raise SystemExit("This test requires a fresh local rec_check_ database owned by recruitment_test.")
    for key in ("ATTENDANCE_SYNC_ENABLED", "LEAVE_CREDIT_ENABLED", "EMAIL_JOBS_ENABLED", "RECRUITMENT_JOBS_ENABLED"):
        os.environ[key] = "false"

    from app.core.db import SessionLocal
    from app.main import app
    from app.models.user import AdminUser
    from tests.leave_helpers import make_user, token_for, bearer
    from tests.test_recruitment_flow import test_join, company

    with SessionLocal() as db, TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        if db.get_bind().url != url or db.query(AdminUser).filter_by(username="tester.hr").count():
            raise SystemExit("Use a fresh test database.")
        admin = make_user(db, "tester.hr", role="HR")
        db.commit()
        client.headers.update(bearer(token_for(client, admin.username)))
        org = company.__wrapped__(client, db, admin)
        original = client.post
        sync = Barrier(2)

        def post(path, **kwargs):
            import app.recruitment.joining as joining
            if not path.endswith("/join") or joining.credit_year.__name__ == "fail":
                return original(path, **kwargs)

            def submit(_):
                with TestClient(app) as worker:
                    sync.wait(timeout=12)
                    return worker.post(path, headers=dict(client.headers), **kwargs)

            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.map(submit, [0, 1])
            assert first.status_code == second.status_code == 200 and first.json() == second.json()
            print("Concurrent join requests returned the same employee.")
            return first

        mp.setattr(client, "post", post)
        test_join(org, client, db, mp)
        if args.capacity:
            last_position(db, app, client, org[0])
        print("PostgreSQL recruitment workflow passed.")


if __name__ == "__main__":
    main()
