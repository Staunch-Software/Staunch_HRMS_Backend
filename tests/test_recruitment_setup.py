"""Settings > Recruitment > Team and approvals, in multi mode."""
from sqlalchemy import select

from app.core import tenancy
from app.core.security import hash_password
from app.models.audit import AuditLog
from app.models.org import Department
from app.models.user import AdminUser
from app.recruitment.models import RecruitmentMember, RecruitmentTenant
from tests.saas_helpers import API, bearer, customers, login, site  # noqa: F401

SETUP = f"{API}/recruitment-setup"


def _seed():
    with tenancy.tenant_session("alpha") as db:
        db.add_all([Department(name="Engineering", code="ENG"), Department(name="Sales", code="SAL")])
        db.add(AdminUser(username="hr.second", hashed_password=hash_password("SecondPass1"), is_active=True))
        db.commit()
        ids = {d.name: d.id for d in db.scalars(select(Department))}
        users = {u.username: u.id for u in db.scalars(select(AdminUser))}
    return ids, users


def _token(client, username="hr.alpha", password=None):
    if username == "hr.alpha":
        return bearer(login(client, "alpha").json()["access_token"])
    done = client.post(f"{API}/auth/login", json={"username": username, "password": password})
    return bearer(done.json()["access_token"])


def test_set_up_recruitment_from_the_app(customers):
    departments, users = _seed()
    with site("alpha") as alpha:
        headers = _token(alpha)
        start = alpha.get(SETUP, headers=headers)
        assert start.status_code == 200, start.text
        body = start.json()
        assert body["companies"] == [] and body["suggested_slug"] == "alpha"
        assert {"hr.alpha", "hr.second"} <= {u["username"] for u in body["users"]}
        assert alpha.get(f"{API}/recruitment/tenants", headers=headers).json() == []

        empty = alpha.put(f"{SETUP}/alpha", headers=headers, json={"name": "Alpha Ltd", "departments": [],
                                                                   "hr_approver_id": users["hr.alpha"]})
        assert empty.status_code == 400 and "department" in empty.json()["detail"]

        saved = alpha.put(f"{SETUP}/alpha", headers=headers, json={
            "name": "Alpha Ltd", "departments": [departments["Engineering"]],
            "hr_approver_id": users["hr.alpha"], "recruiters": [users["hr.second"]]})
        assert saved.status_code == 200, saved.text
        company = saved.json()["companies"][0]
        assert company["slug"] == "alpha" and company["enabled"] is True
        assert company["departments"] == [departments["Engineering"]]
        assert company["recruiters"] == [users["hr.second"]]
        assert company["careers_url"].endswith("/careers/alpha")
        roles = alpha.get(f"{API}/recruitment/tenants", headers=headers).json()
        assert [r["role"] for r in roles] == ["HR"]

        more = alpha.put(f"{SETUP}/alpha", headers=headers, json={
            "name": "Alpha Ltd", "departments": [departments["Sales"]], "hr_approver_id": users["hr.alpha"]})
        assert more.status_code == 200
        assert sorted(more.json()["companies"][0]["departments"]) == sorted(departments.values())
        assert more.json()["companies"][0]["recruiters"] == []

    with tenancy.tenant_session("alpha") as db:
        assert db.scalar(select(AuditLog).where(AuditLog.action == "recruitment.setup")) is not None
        assert db.scalars(select(RecruitmentMember.user_id)).all() == [users["hr.alpha"]]


def test_rules_are_explained_by_name(customers):
    departments, users = _seed()
    with site("alpha") as alpha:
        headers = _token(alpha)
        base = {"name": "Alpha Ltd", "departments": [departments["Engineering"]], "hr_approver_id": users["hr.alpha"]}
        same = alpha.put(f"{SETUP}/alpha", headers=headers, json={**base, "finance_approver_id": users["hr.alpha"]})
        assert same.status_code == 400 and "different person" in same.json()["detail"]
        manager = alpha.put(f"{SETUP}/alpha", headers=headers, json={**base, "managers": [users["hr.second"]]})
        assert manager.status_code == 400 and "hr.second is not linked to an employee" in manager.json()["detail"]
        twice = alpha.put(f"{SETUP}/alpha", headers=headers, json={
            **base, "recruiters": [users["hr.second"]], "finance_approver_id": users["hr.second"]})
        assert twice.status_code == 400 and "both recruiter and approver" in twice.json()["detail"]
        assert alpha.put(f"{SETUP}/Alpha_Co", headers=headers, json=base).status_code == 400


def test_only_the_hr_approver_changes_it_afterwards(customers):
    departments, users = _seed()
    with site("alpha") as alpha:
        owner = _token(alpha)
        base = {"name": "Alpha Ltd", "departments": [departments["Engineering"]], "hr_approver_id": users["hr.alpha"]}
        assert alpha.put(f"{SETUP}/alpha", headers=owner, json=base).status_code == 200
        other = _token(alpha, "hr.second", "SecondPass1")
        view = alpha.get(SETUP, headers=other).json()["companies"][0]
        assert view["can_edit"] is False and "hr.alpha" in view["edit_note"]
        refused = alpha.put(f"{SETUP}/alpha", headers=other, json={**base, "hr_approver_id": users["hr.second"]})
        assert refused.status_code == 403

        off = alpha.put(f"{SETUP}/alpha", headers=owner, json={**base, "enabled": False})
        assert off.status_code == 200 and off.json()["companies"][0]["enabled"] is False
    with tenancy.tenant_session("alpha") as db:
        assert db.scalar(select(RecruitmentTenant.enabled)) is False


def test_needs_a_signed_in_hr_login(customers):
    with site("alpha") as alpha:
        assert alpha.get(SETUP).status_code == 401
        assert alpha.put(f"{SETUP}/alpha", json={"name": "Alpha Ltd"}).status_code == 401
