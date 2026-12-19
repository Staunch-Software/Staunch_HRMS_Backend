from datetime import date, timedelta
from types import SimpleNamespace

from app.models.audit import AuditLog
from app.models.org import Designation
from app.recruitment.configure import configure
from app.recruitment.models import HiringRequestVersion, Opening
from tests.leave_helpers import bearer, make_department, make_employee, make_user, token_for

API = "/api/v1/recruitment/tenants"


def provision(db, slug, department, manager, hr, manager_approver=None, finance_approver=None, recruiter=None):
    return configure(db, SimpleNamespace(
        slug=slug, name=slug.title(), department=[department.id], disable=False,
        hr_approver=hr.id, recruiter=[recruiter.id] if recruiter else [],
        manager=[manager.id], manager_approver=manager_approver.id if manager_approver else None,
        finance_approver=finance_approver.id if finance_approver else None,
    ))


def make_recruitment_org(db, suffix):
    head = make_employee(db, f"{suffix}001", f"Manager {suffix}")
    department = make_department(db, f"REC-{suffix}", head)
    head.department_id = department.id
    designation = Designation(name=f"Engineer {suffix}", department_id=department.id)
    db.add(designation)
    manager = make_user(db, f"rec.manager.{suffix}", head)
    db.flush()
    return department, designation, manager


def request_values(department, designation):
    return {
        "department_id": department.id, "designation_id": designation.id, "headcount": 2,
        "request_type": "NEW", "employment_type": "FULL_TIME", "work_location": "Chennai",
        "currency": "INR", "annual_budget": "1500", "salary_min": "500", "salary_max": "1000",
        "target_join_date": (date.today() + timedelta(days=30)).isoformat(),
        "justification": "Staff the support team", "experience_min": "1", "experience_max": "3",
    }


def opening_values(row):
    return {
        "request_id": row["id"], "request_version": row["version"],
        "title": "QA Engineer", "description": "Test the HRMS release", "slug": "qa-engineer",
        "target_count": 1, "city": "Chennai", "country": "IN", "workplace_type": "ONSITE",
        "employment_type": "FULL_TIME", "salary_min": "500", "salary_max": "800",
        "experience_min": "1", "experience_max": "3",
        "deadline": (date.today() + timedelta(days=14)).isoformat(), "visibility": "INTERNAL",
    }


def data(response, expected=200):
    assert response.status_code == expected, response.text
    return response.json()


def test_recruitment_signed_approvals_and_allocation(client, db_session, seeded_admin):
    db = db_session
    dept, designation, manager = make_recruitment_org(db, "A")
    recruiter = make_user(db, "rec.recruiter", role="HR")
    supervisor = make_user(db, "rec.supervisor", make_employee(db, "ASUP", "Supervisor"))
    finance = make_user(db, "rec.finance", make_employee(db, "AFIN", "Finance"))
    tenant = provision(db, "alpha", dept, manager, seeded_admin, supervisor, finance, recruiter)
    manager_headers = bearer(token_for(client, manager.username))
    supervisor_headers = bearer(token_for(client, supervisor.username))
    finance_headers = bearer(token_for(client, finance.username))
    recruiter_headers = bearer(token_for(client, recruiter.username))
    base = f"{API}/{tenant.id}"
    values = request_values(dept, designation)

    assert data(client.get(API, headers=manager_headers)) == [{"id": tenant.id, "name": "Alpha", "role": "MANAGER"}]
    assert len(data(client.get(f"{base}/departments", headers=manager_headers))) == 1
    row = data(client.post(f"{base}/requests", json=values, headers=manager_headers), 201)
    path = f"{base}/requests/{row['id']}"
    denied = client.post(f"{base}/openings", json=opening_values(row), headers=recruiter_headers)
    assert denied.status_code == 409
    row = data(client.post(f"{path}/submit", json={"version": row["version"]}, headers=manager_headers))
    assert row["status"] == "PENDING"
    assert not row["can_decide"]
    decision = {"version": row["version"], "decision": "APPROVED"}
    assert client.post(f"{path}/decision", json=decision, headers=finance_headers).status_code == 403
    assert client.post(f"{path}/decision", json=decision).status_code == 403
    assert client.post(f"{path}/decision", json={**decision, "decision": "RETURNED"},
                       headers=supervisor_headers).status_code == 422

    row = data(client.post(f"{path}/decision", json={**decision, "decision": "RETURNED", "reason": "Clarify budget"},
                           headers=supervisor_headers))
    assert row["status"] == "RETURNED"
    assert client.post(f"{path}/submit", json={"version": row["version"]}, headers=manager_headers).status_code == 409
    row = data(client.put(path, json={**values, "justification": "Support expansion", "version": row["version"]},
                          headers=manager_headers))
    assert row["revision"] == 2
    saved = db.get(HiringRequestVersion, (row["id"], 1))
    assert saved.justification == "Staff the support team"
    row = data(client.post(f"{path}/submit", json={"version": row["version"]}, headers=manager_headers))
    for approver in (supervisor_headers, None, finance_headers):
        decision = {"version": row["version"], "decision": "APPROVED"}
        kwargs = {"headers": approver} if approver else {}
        row = data(client.post(f"{path}/decision", json=decision, **kwargs))
    assert row["status"] == "APPROVED"
    assert len(row["approvals"]) == 6
    assert row["approvals"][0]["reason"] == "Clarify budget"
    assert row["approvals"][-1]["decided_at"]
    assert client.post(f"{path}/decision", json=decision, headers=finance_headers).status_code == 409
    assert client.post(f"{base}/openings", json=opening_values(row), headers=manager_headers).status_code == 403

    first = data(client.post(f"{base}/openings", json=opening_values(row), headers=recruiter_headers), 201)
    assert first["status"] == "DRAFT" and first["request_revision"] == 2
    assert client.post(f"{base}/openings", json=opening_values(row), headers=recruiter_headers).status_code == 409
    row = data(client.get(path))
    assert row["allocated_count"] == 1
    assert client.post(f"{base}/openings", json={**opening_values(row), "slug": "qa-2"}).status_code == 409
    assert client.post(f"{base}/openings", json={
        **opening_values(row), "slug": "qa-2", "salary_max": "700", "target_count": 2,
    }).status_code == 409
    data(client.post(f"{base}/openings", json={**opening_values(row), "slug": "qa-2", "salary_max": "700"}), 201)
    assert data(client.get(f"{base}/openings"))["total"] == 2
    assert data(client.get(f"{base}/requests?status=APPROVED&q={row['code']}"))["total"] == 1
    assert db.query(Opening).count() == 2
    assert db.query(AuditLog).filter(AuditLog.action == "recruitment.opening_create").count() == 2
    # Recruitment work is part of the main Activity History, under its own category.
    listed = data(client.get("/api/v1/audit-logs?category=recruitment"))
    assert listed["total"] >= 2
    assert {item["category"] for item in listed["items"]} == {"recruitment"}


def test_company_department_and_record_access(client, db_session, seeded_admin):
    db = db_session
    dept_a, des_a, manager_a = make_recruitment_org(db, "A")
    dept_b, des_b, manager_b = make_recruitment_org(db, "B")
    hr_b = make_user(db, "rec.hr.b", role="HR")
    unrelated_hr = make_user(db, "rec.outsider", role="HR")
    one = provision(db, "alpha", dept_a, manager_a, seeded_admin)
    two = provision(db, "beta", dept_b, manager_b, hr_b)
    url_a, url_b = f"{API}/{one.id}", f"{API}/{two.id}"
    manager_headers = bearer(token_for(client, manager_a.username))
    hr_b_headers = bearer(token_for(client, hr_b.username))
    outsider_headers = bearer(token_for(client, unrelated_hr.username))

    assert data(client.get(API, headers=outsider_headers)) == []
    assert client.get(f"{url_a}/requests", headers=outsider_headers).status_code == 404
    assert client.get(f"{url_b}/requests", headers=manager_headers).status_code == 404
    assert client.post(f"{url_a}/requests", json=request_values(dept_b, des_b)).status_code == 422
    assert client.post(f"{url_a}/requests", json=request_values(dept_a, des_b)).status_code == 422
    assert client.get(f"{url_a}/departments/{dept_b.id}/replacement-employees?q=Manager").status_code == 404

    row = data(client.post(f"{url_a}/requests", json=request_values(dept_a, des_a), headers=manager_headers), 201)
    assert client.get(f"{url_b}/requests/{row['id']}", headers=hr_b_headers).status_code == 404
    assert data(client.get(f"{url_b}/requests", headers=hr_b_headers)) == {"items": [], "total": 0}

    from app.recruitment.models import RecruitmentTenant
    db.get(RecruitmentTenant, one.id).enabled = False
    db.commit()
    assert data(client.get(API, headers=manager_headers)) == []
    assert client.get(f"{url_a}/requests/{row['id']}", headers=manager_headers).status_code == 404
