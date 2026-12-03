"""Go-live Excel imports: pay profiles, opening salary/TDS, opening leave
balances, and the employee master export round trip. Synthetic data only."""
from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import Workbook, load_workbook

from app.db.seed.pay_groups_seed import seed_pay_groups
from app.db.seed.statutory_seed import seed_tds
from app.models.employee import EmployeeBankAccount
from app.models.leave import ENTRY_ADJUSTMENT, LeaveLedger
from app.models.pay_group import EmployeePayProfile
from app.models.pay_schedule import PaySchedule
from app.models.payroll_run import PayrollRun, PayrollRunLineItem
from app.models.statutory import EmployeeTaxDeclaration
from app.services.employee_import import service
from app.services.employee_import.export import build_master_export
from app.services.employee_import.workbook import read_master_workbook
from app.services.leave.balance import balance, leave_year_for
from app.services.payroll_engine.statutory.tds import year_to_date
from tests.leave_helpers import bearer, make_employee, make_user, seed_types, token_for

API = "/api/v1/data-imports"
TIERS = [
    {"min_service_months": 0, "days_per_month": 1, "carry_forward": False, "carry_forward_limit": None},
    {"min_service_months": 12, "days_per_month": 2, "carry_forward": True, "carry_forward_limit": None},
]


def xlsx(headings, *rows):
    wb = Workbook()
    ws = wb.active
    ws.append(list(headings))
    for row in rows:
        ws.append(list(row))
    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def preview(client, kind, content):
    files = {"file": ("data.xlsx", content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
    response = client.post(f"{API}/{kind}/preview", files=files)
    assert response.status_code == 200, response.text
    return response.json()


def commit(client, kind, batch_id):
    response = client.post(f"{API}/{kind}/commit", json={"batch_id": batch_id})
    assert response.status_code == 200, response.text
    return response.json()


def by_code(body):
    return {r["employee_code"]: r for r in body["rows"]}


# --- Pay profiles ----------------------------------------------------------------

PROFILE_HEADINGS = ("Employee ID", "Employee Name", "Pay Group", "Effective From", "Monthly Salary", "Day Wage",
                    "Skill Level", "PF Applicable", "ESI Applicable", "PF Cap", "Fixed Monthly Amount")


def test_pay_profile_import_creates_then_is_unchanged(client, db_session):
    seed_pay_groups(db_session)
    make_employee(db_session, "P1", first="Arun", joined=date(2024, 1, 1))
    make_employee(db_session, "P2", first="Bala", joined=date(2024, 1, 1))

    template = client.get(f"{API}/pay-profiles/template")
    assert template.status_code == 200
    sheet = load_workbook(BytesIO(template.content)).worksheets[0]
    assert [c.value for c in sheet[1]] == list(PROFILE_HEADINGS)
    assert {sheet.cell(row=r, column=1).value for r in range(2, sheet.max_row + 1)} == {"P1", "P2"}

    content = xlsx(PROFILE_HEADINGS,
                   ("P1", "", "CHENNAI_HO", "01-12-2026", 30000, None, None, "Yes", "", None, None),
                   ("P2", "", "", None, None, None, None, None, None, None, None),
                   ("P9", "", "CHENNAI_HO", "01-12-2026", 20000, None, None, None, None, None, None),
                   ("P1", "", "NOPE", "01-12-2026", 1, None, None, None, None, None, None))
    body = preview(client, "pay-profiles", content)
    rows = body["rows"]
    assert [r["action"] for r in rows] == ["new", "skipped", "error", "error"]
    assert "not found" in rows[2]["errors"][0]
    assert any("does not exist" in e for e in rows[3]["errors"])
    assert db_session.query(EmployeePayProfile).count() == 0

    result = commit(client, "pay-profiles", body["batch_id"])
    assert result["result"] == {"saved": 1}
    profile = db_session.query(EmployeePayProfile).one()
    assert profile.monthly_salary == Decimal("30000.00")
    assert profile.pf_applicable is True and profile.esi_applicable is None
    assert profile.effective_from == date(2026, 12, 1)

    again = preview(client, "pay-profiles", content)
    assert again["rows"][0]["action"] == "unchanged"


def test_pay_profile_import_rejects_backdating(client, db_session):
    seed_pay_groups(db_session)
    make_employee(db_session, "P1", joined=date(2024, 1, 1))
    first = xlsx(PROFILE_HEADINGS, ("P1", "", "CHENNAI_HO", "01-12-2026", 30000) + (None,) * 6)
    commit(client, "pay-profiles", preview(client, "pay-profiles", first)["batch_id"])
    earlier = xlsx(PROFILE_HEADINGS, ("P1", "", "CHENNAI_HO", "01-11-2026", 35000) + (None,) * 6)
    row = preview(client, "pay-profiles", earlier)["rows"][0]
    assert row["action"] == "error" and "before the current profile" in row["errors"][0]


def test_missing_required_heading_is_a_400(client, db_session):
    files = {"file": ("x.xlsx", xlsx(("Employee ID", "Salary"), ("P1", 1)), "application/octet-stream")}
    response = client.post(f"{API}/pay-profiles/preview", files=files)
    assert response.status_code == 400
    assert "Pay Group" in response.json()["detail"]
    assert client.get(f"{API}/unknown/template").status_code == 404


# --- Opening salary and TDS ------------------------------------------------------

YTD_HEADINGS = ("Employee ID", "Employee Name", "Financial Year", "Paid Up To", "Gross Salary Paid", "TDS Deducted",
                "Tax Regime")


def _run(db, employee, period_end, gross, tds):
    schedule = db.query(PaySchedule).first()
    if schedule is None:
        schedule = PaySchedule(schedule_name="Monthly", pay_frequency="Monthly",
                               payment_day_rule={"type": "LastDayOfMonth"}, holiday_adjustment="Before",
                               is_active=True, applies_to=None)
        db.add(schedule)
        db.flush()
    run = PayrollRun(pay_schedule_id=schedule.id, period_start=period_end.replace(day=1), period_end=period_end,
                     pay_date=period_end, status="Approved")
    db.add(run)
    db.flush()
    db.add(PayrollRunLineItem(
        payroll_run_id=run.id, employee_id=employee.id, employee_snapshot={}, gross_earnings=gross,
        total_deductions=tds, total_reimbursements=0, net_pay=gross - tds, status="Included",
        computation_breakdown=[
            {"component_code": "BASIC", "component_type": "Earning", "resolved_amount": gross},
            {"component_code": "TDS", "component_type": "Deduction", "resolved_amount": tds},
        ],
    ))
    db.commit()


def test_opening_ytd_import_feeds_the_tds_year_to_date(client, db_session):
    seed_tds(db_session)
    employee = make_employee(db_session, "T1", joined=date(2024, 1, 1))
    make_employee(db_session, "T2", joined=date(2024, 1, 1))
    # A test run in the opening months is replaced by the opening figures; a
    # run after them still counts.
    _run(db_session, employee, date(2026, 10, 31), 99999, 9999)
    _run(db_session, employee, date(2026, 12, 31), 50000, 2000)

    content = xlsx(YTD_HEADINGS,
                   ("T1", "", "2026-27", "2026-11", 400000, 20000, "old"),
                   ("T2", "", "2026-27", "2026-11", None, None, None),
                   ("T1", "", "2026-27", "2027-05", 1, 1, None))
    body = preview(client, "opening-ytd", content)
    actions = [r["action"] for r in body["rows"]]
    assert actions == ["new", "skipped", "error"]
    assert any("ignored for TDS" in w for w in body["rows"][0]["warnings"])

    commit(client, "opening-ytd", body["batch_id"])
    declaration = db_session.query(EmployeeTaxDeclaration).one()
    assert declaration.financial_year == "2026-27"
    assert declaration.opening_gross == Decimal("400000.00")
    assert declaration.opening_tds == Decimal("20000.00")
    assert declaration.opening_through == date(2026, 11, 30)
    assert declaration.regime_choice == "Old"

    assert year_to_date(db_session, employee.id, date(2026, 12, 31)) == (Decimal("400000.00"), Decimal("20000.00"))
    assert year_to_date(db_session, employee.id, date(2027, 1, 31)) == (Decimal("450000.00"), Decimal("22000.00"))

    again = preview(client, "opening-ytd", xlsx(YTD_HEADINGS, ("T1", "", "2026-27", "Nov-2026", 400000, 20000, "")))
    assert again["rows"][0]["action"] == "unchanged"


def test_opening_ytd_rejects_a_bad_financial_year(client, db_session):
    make_employee(db_session, "T1")
    row = preview(client, "opening-ytd", xlsx(YTD_HEADINGS, ("T1", "", "2026-28", "2026-11", 1, 0, None)))["rows"][0]
    assert row["action"] == "error" and "2026-27" in row["errors"][0]


# --- Opening leave balances ------------------------------------------------------

@pytest.fixture()
def leave_types(db_session):
    types = seed_types(db_session)
    types["CL"].credit_mode = "MONTHLY_TIERED"
    types["CL"].service_tiers = TIERS
    db_session.commit()
    return types


def test_leave_opening_posts_the_difference(client, db_session, leave_types):
    senior = make_employee(db_session, "L1", joined=date(2020, 1, 1))
    junior = make_employee(db_session, "L2", joined=date.today().replace(day=1))
    year = leave_year_for(db_session, date.today())

    template = load_workbook(BytesIO(client.get(f"{API}/leave-opening/template").content)).worksheets[0]
    headings = [c.value for c in template[1]]
    assert headings == ["Employee ID", "Employee Name", "CL Balance", "SL Balance", "EL Balance"]
    assert db_session.query(LeaveLedger).count() == 0  # the template computes in a rolled-back savepoint

    content = xlsx(("Employee ID", "Employee Name", "CL", "Sick Leave", "EL Balance"),
                   ("L1", "", 5.5, None, 20),
                   ("L2", "", 4, None, None),
                   ("L1", "", 1, None, None),
                   ("L3", "", 1.25, None, None))
    body = preview(client, "leave-opening", content)
    rows = body["rows"]
    assert [r["action"] for r in rows] == ["new", "unchanged", "error", "error"]
    assert rows[0]["changes"] == [f"CL {_fmt(balance_after(db_session, senior, leave_types['CL'], year))} -> 5.5",
                                  "EL 15 -> 20"]
    assert "under 1 year" in rows[1]["warnings"][0]
    assert db_session.query(LeaveLedger).count() == 0

    result = commit(client, "leave-opening", body["batch_id"])
    assert result["result"] == {"saved": 1, "entries": 2}
    assert balance(db_session, senior.id, leave_types["CL"].id, year) == Decimal("5.5")
    assert balance(db_session, senior.id, leave_types["EL"].id, year) == Decimal("20")
    notes = [r.note for r in db_session.query(LeaveLedger).filter(LeaveLedger.entry_type == ENTRY_ADJUSTMENT)]
    assert sorted(notes) == ["Opening balance from Excel (set to 20)", "Opening balance from Excel (set to 5.5)"]
    assert junior.id not in {r.employee_id for r in db_session.query(LeaveLedger)
                             .filter(LeaveLedger.entry_type == ENTRY_ADJUSTMENT)}

    again = preview(client, "leave-opening", content)
    assert again["rows"][0]["action"] == "unchanged"


def balance_after(db, employee, leave_type, year):
    """CL the senior employee will have once the credits up to today exist."""
    months = date.today().month
    return Decimal(2 * months)


def _fmt(value):
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def test_leave_opening_needs_a_leave_type_column(client, db_session, leave_types):
    files = {"file": ("x.xlsx", xlsx(("Employee ID", "Name"), ("L1", "x")), "application/octet-stream")}
    response = client.post(f"{API}/leave-opening/preview", files=files)
    assert response.status_code == 400
    assert "CL, SL, EL" in response.json()["detail"]


# --- Employee master export and access ------------------------------------------

def test_master_export_round_trips_unchanged(client, db_session):
    employee = make_employee(db_session, "STEMP0001", first="Arun", joined=date(2024, 4, 1))
    employee.last_name = "Kumar"
    employee.pan_number = "ABCDE1234F"
    employee.aadhaar_number = "123412341234"
    employee.mobile_number = "9876543210"
    employee.pf_applicable = True
    employee.payroll_exempt = True
    employee.work_email = "arun@example.com"
    db_session.add(EmployeeBankAccount(employee_id=employee.id, bank_name="ICICI Bank", account_holder_name="Arun Kumar",
                                       account_number="001234567890", ifsc_code="ICIC0000001", is_primary=True,
                                       is_active=True))
    db_session.commit()

    content, count = build_master_export(db_session)
    assert count == 1
    parsed = read_master_workbook(content)
    result = service.preview(db_session, parsed)
    assert result["summary"]["unchanged"] == 1, result["rows"]

    response = client.get("/api/v1/employees/import/master/export")
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content)).worksheets[0]
    headings = [c.value for c in sheet[1]]
    assert sheet.cell(row=2, column=headings.index("Account Number") + 1).value == "001234567890"
    assert sheet.cell(row=2, column=headings.index("Payroll Exempt") + 1).value == "Yes"


def test_data_imports_are_hr_only(client, db_session):
    employee = make_employee(db_session, "E1")
    make_user(db_session, "emp", employee=employee)
    headers = bearer(token_for(client, "emp"))
    assert client.get(f"{API}/pay-profiles/template", headers=headers).status_code == 403
    assert client.get("/api/v1/employees/import/master/export", headers=headers).status_code == 403
