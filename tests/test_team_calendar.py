"""Team leave calendar: per-person day data and who may see it."""
from datetime import date, time
from decimal import Decimal

import pytest

from app.models.attendance_policy import Holiday
from app.models.leave import LeaveApplication, PermissionRequest
from app.models.wfh import WfhRequest
from tests.leave_helpers import API, bearer, make_department, make_employee, make_user, seed_types, token_for


@pytest.fixture()
def team(db_session):
    db = db_session
    types = seed_types(db)
    manager = make_employee(db, "M1", "Meena")
    ops = make_department(db, "OPS", manager)
    asha = make_employee(db, "E1", "Asha", department=ops)
    ravi = make_employee(db, "E2", "Ravi", manager=manager)
    outsider = make_employee(db, "E3", "Kumar", department=make_department(db, "FIN"))
    make_employee(db, "E4", "Gone", department=ops, status="Inactive")
    users = {"manager": make_user(db, "mgr", manager), "asha": make_user(db, "asha", asha),
             "outsider": make_user(db, "kumar", outsider)}
    db.add_all([
        LeaveApplication(employee_id=asha.id, leave_type_id=types["CL"].id, from_date=date(2026, 11, 9),
                         to_date=date(2026, 11, 11), from_half="SECOND_HALF", to_half="FIRST_HALF",
                         days=Decimal("2"), status="APPROVED"),
        LeaveApplication(employee_id=ravi.id, leave_type_id=types["SL"].id, from_date=date(2026, 11, 12),
                         to_date=date(2026, 11, 12), from_half="FULL", to_half="FULL", days=Decimal("1"),
                         status="PENDING_MANAGER"),
        LeaveApplication(employee_id=ravi.id, leave_type_id=types["CL"].id, from_date=date(2026, 11, 13),
                         to_date=date(2026, 11, 13), from_half="FULL", to_half="FULL", days=Decimal("1"),
                         status="REJECTED"),
        WfhRequest(employee_id=ravi.id, from_date=date(2026, 11, 16), to_date=date(2026, 11, 16), half="FIRST_HALF",
                   days=Decimal("0.5"), status="APPROVED"),
        PermissionRequest(employee_id=asha.id, date=date(2026, 11, 17), from_time=time(10), to_time=time(11),
                          minutes=60, status="PENDING_HR"),
        LeaveApplication(employee_id=outsider.id, leave_type_id=types["CL"].id, from_date=date(2026, 11, 9),
                         to_date=date(2026, 11, 9), from_half="FULL", to_half="FULL", days=Decimal("1"),
                         status="APPROVED"),
        Holiday(date=date(2026, 11, 19), name="Founders Day", is_active=True),
    ])
    db.commit()
    return {"db": db, "manager": manager, "asha": asha, "ravi": ravi, "outsider": outsider, "users": users}


def _entries(person, day):
    return next((d["entries"] for d in person["days"] if d["date"] == day), [])


def test_manager_sees_only_their_team_with_day_details(client, team):
    headers = bearer(token_for(client, "mgr"))
    response = client.get(f"{API}/me/team-calendar", params={"month": "2026-11"}, headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["date_from"] == "2026-11-01" and data["date_to"] == "2026-11-30" and len(data["days"]) == 30
    people = {p["employee_code"]: p for p in data["people"]}
    assert set(people) == {"E1", "E2"}

    asha, ravi = people["E1"], people["E2"]
    [first] = _entries(asha, "2026-11-09")
    assert first["kind"] == "LEAVE" and first["status"] == "APPROVED" and first["label"] == "CL"
    assert first["half"] == "SECOND_HALF"
    assert _entries(asha, "2026-11-10")[0]["half"] == "FULL"
    assert _entries(asha, "2026-11-11")[0]["half"] == "FIRST_HALF"
    [pending] = _entries(ravi, "2026-11-12")
    assert pending["status"] == "PENDING" and pending["label"] == "SL"
    assert _entries(ravi, "2026-11-13") == []
    [wfh] = _entries(ravi, "2026-11-16")
    assert wfh["kind"] == "WFH" and wfh["half"] == "FIRST_HALF"
    [permission] = _entries(asha, "2026-11-17")
    assert permission["kind"] == "PERMISSION" and permission["detail"] == "10:00-11:00"
    assert permission["status"] == "PENDING"
    [holiday] = _entries(asha, "2026-11-19")
    assert holiday["kind"] == "HOLIDAY" and holiday["label"] == "Founders Day"
    assert _entries(asha, "2026-11-08")[0]["kind"] == "WEEKLY_OFF"


def test_range_query_and_validation(client, team):
    headers = bearer(token_for(client, "mgr"))
    data = client.get(f"{API}/me/team-calendar", params={"from": "2026-11-10", "to": "2026-11-12"},
                      headers=headers).json()
    assert [d["date"] for d in data["days"]] == ["2026-11-10", "2026-11-11", "2026-11-12"]
    assert client.get(f"{API}/me/team-calendar", params={"from": "2026-11-10", "to": "2027-02-10"},
                      headers=headers).status_code == 422
    assert client.get(f"{API}/me/team-calendar", params={"month": "2026-13"}, headers=headers).status_code == 422


def test_employee_without_team_is_forbidden(client, team):
    for username in ("asha", "kumar"):
        response = client.get(f"{API}/me/team-calendar", params={"month": "2026-11"},
                              headers=bearer(token_for(client, username)))
        assert response.status_code == 403


def test_hr_calendar_all_or_one_department(client, team):
    everyone = client.get(f"{API}/leave/team-calendar", params={"month": "2026-11"}).json()
    assert {p["employee_code"] for p in everyone["people"]} == {"M1", "E1", "E2", "E3"}
    ops_id = team["asha"].department_id
    ops = client.get(f"{API}/leave/team-calendar", params={"month": "2026-11", "department_id": ops_id}).json()
    assert {p["employee_code"] for p in ops["people"]} == {"E1"}
    same = client.get(f"{API}/leave/team-calendar",
                      params={"from": "2026-11-09", "to": "2026-11-09", "same_department_as": team["outsider"].id}).json()
    assert {p["employee_code"] for p in same["people"]} == {"E3"}
    assert client.get(f"{API}/leave/team-calendar", params={"month": "2026-11"},
                      headers=bearer(token_for(client, "mgr"))).status_code == 403
