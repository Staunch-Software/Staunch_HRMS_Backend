from datetime import date

from app.models.audit import AuditLog
from tests.saas_helpers import customers  # noqa: F401
from tests.leave_helpers import API, bearer, make_employee, make_user, token_for

URL = f"{API}/shifts"
NIGHT = dict(name="Night", start_time="22:00", end_time="06:00", color="#727fed")


def test_roster_lifecycle(client, db_session):
    employee = make_employee(db_session, "Q1", "Uma")
    first = client.post(URL, json=NIGHT)
    assert first.status_code == 201
    key = first.json()["id"]
    url = f"{URL}/{key}"
    assert client.post(URL, json=dict(NIGHT, name=" night ")).status_code == 409
    assert client.put(url, json=dict(NIGHT, name="Late")).json()["name"] == "Late"
    payload = dict(employee_id=employee.id, shift_id=key, work_date="2026-12-31")
    assignment = client.post(URL + "/assignments", json=payload)
    assert assignment.status_code == 201
    roster = client.get(URL + "?month=2026-12").json()
    assert roster["employees"] == [dict(id=employee.id, code="Q1", name="Uma", active=True)]
    assert roster["assignments"] == [assignment.json()]
    assert client.get(URL + "?month=2027-01").json()["assignments"] == []
    assert client.get(URL + "?month=2027-01&span=grid").json()["assignments"] == [assignment.json()]
    annual = client.get(URL + "?month=2026-01&span=year").json()
    assert annual["daily"] == {"2026-12-31": 1} and not annual["assignments"]
    assert not client.get(URL + "?month=2026-01&span=year&employee_id=98765").json()["daily"]
    assert client.get(URL + "?month=2026-01&span=invalid").status_code == 422
    assert client.post(URL + "/assignments", json=payload).status_code == 409
    assert client.put(url, json=dict(NIGHT, start_time="21:30")).status_code == 409
    assert client.delete(url).status_code == 409
    morning = client.post(URL, json=dict(NIGHT, name="Early", start_time="05:00", end_time="13:00")).json()
    early = dict(payload, shift_id=morning["id"], work_date="2027-01-01")
    assert client.post(URL + "/assignments", json=early).status_code == 409
    assert client.delete(URL + "/assignments/" + str(assignment.json()["id"])).status_code == 204
    assert client.post(URL + "/assignments", json=early).status_code == 201
    assert client.post(URL + "/assignments", json=payload).status_code == 409
    assert client.delete(url).status_code == 204
    assert client.delete(url).status_code == 404
    actions = {a.action for a in db_session.query(AuditLog).all()}
    assert {"shift.create", "shift.update", "shift.delete", "shift.assign", "shift.unassign"} <= actions


def test_validation_and_access(client, db_session):
    for invalid in (dict(name="  "), dict(start_time="25:00"), dict(color="red"), dict(end_time="22:00")):
        assert client.post(URL, json={**NIGHT, **invalid}).status_code == 422
    assert client.get(URL + "?month=2026-13").status_code == 422
    assert client.get(URL + "?month=2026-05", headers={"Authorization": ""}).status_code == 401
    person = make_employee(db_session, "Q2", joined=date(2026, 1, 2))
    former = make_employee(db_session, "Q3", status="Inactive")
    key = client.post(URL, json=NIGHT).json()["id"]
    payload = dict(work_date="2026-01-01", shift_id=key)
    for employee_id, status in ((person.id, 422), (former.id, 422), (99999, 404)):
        result = client.post(URL + "/assignments", json=dict(payload, employee_id=employee_id))
        assert result.status_code == status
    make_user(db_session, "staff", employee=person)
    headers = bearer(token_for(client, "staff"))
    assert client.get(URL + "?month=2026-01", headers=headers).status_code == 403
    assert client.post(URL, json=NIGHT, headers=headers).status_code == 403
    assert client.delete(f"{URL}/{key}", headers=headers).status_code == 403


def test_my_roster_only_contains_own_assignments(client, db_session):
    first = make_employee(db_session, "Q4")
    second = make_employee(db_session, "Q5")
    make_user(db_session, "roster.staff", employee=first)
    key = client.post(URL, json=NIGHT).json()["id"]
    for day, employee in (("2026-03-01", first), ("2026-03-02", second), ("2026-04-01", first)):
        assert client.post(URL + "/assignments", json=dict(employee_id=employee.id, shift_id=key,
                                                          work_date=day)).status_code == 201
    headers = bearer(token_for(client, "roster.staff"))
    response = client.get(f"{API}/me/shifts?month=2026-03&employee_id={second.id}", headers=headers)
    assert response.status_code == 200
    assert response.json() == [dict(NIGHT, id=key, work_date="2026-03-01")]


def test_rosters_respect_tenant_and_module(customers):
    from app.control import service
    from app.control.db import control_session
    from tests.saas_helpers import login, site

    for slug in ("alpha", "beta"):
        with site(slug) as client:
            client.headers.update(bearer(login(client, slug).json()["access_token"]))
            assert client.get(URL + "?month=2026-01").json()["shifts"] == []
            if slug == "alpha":
                assert client.post(URL, json=NIGHT).status_code == 201
    with control_session() as db:
        service.set_modules(db, "alpha", {"attendance": False})
        db.commit()
    with site("alpha") as client:
        client.headers.update(bearer(login(client, "alpha").json()["access_token"]))
        assert client.get(URL + "?month=2026-01").status_code == 403
        assert client.post(URL, json=NIGHT).status_code == 403
