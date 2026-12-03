"""HR reports, statutory files (PF ECR, ESI, TDS 24Q), payroll summary, bank
reconciliation and the employee data check."""
import io
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.db.seed.statutory_seed import seed_esi_config, seed_pf_config, seed_tds
from app.models.attendance_month import AttendanceMonthResult
from app.models.audit import AuditLog
from app.models.disbursement import DisbursementBatch, DisbursementBatchItem
from app.models.employee import EmployeeBankAccount
from app.models.leave import LeaveApplication, LeaveLedger
from app.models.pay_group import EmployeePayProfile, PayGroup
from app.models.pay_schedule import PaySchedule
from app.models.payroll_run import PayrollRun, PayrollRunLineItem
from app.models.statutory import EmployeeTaxDeclaration
from app.services.leave.balance import leave_year_for
from app.services.reports.common import Filters, collect_pay
from app.services.reports.pf_ecr import PFRates, build_member, epf_wages_for
from tests.leave_helpers import (
    bearer, make_department, make_employee, make_location, make_user, seed_types, token_for,
)

API = "/api/v1"
D = Decimal


@pytest.fixture()
def payroll(db_session):
    seed_pf_config(db_session)
    seed_esi_config(db_session)
    seed_tds(db_session)
    schedule = PaySchedule(schedule_name="Monthly", pay_frequency="Monthly",
                           payment_day_rule={"type": "LastDayOfMonth"}, holiday_adjustment="Before", is_active=True)
    ho = PayGroup(code="HO", name="Head Office", calc_model="FORMULA", params={})
    site = PayGroup(code="SITE", name="Site", calc_model="FORMULA", params={})
    db_session.add_all([schedule, ho, site])
    db_session.commit()
    return {"schedule": schedule, "ho": ho, "site": site}


def make_run(db, ctx, group, start, end, status="Approved", pay_date=None):
    run = PayrollRun(pay_schedule_id=ctx["schedule"].id, pay_group_id=group.id, period_start=start,
                     period_end=end, pay_date=pay_date or end, status=status)
    db.add(run)
    db.commit()
    return run


def add_line(db, run, emp, gross, *, pf=0, pf_wages=None, pf_er=0, esi=0, esi_er=0, esi_wages=None, tds=0,
             pt=0, paid=30, lop=0, status="Included"):
    breakdown = [
        {"component_code": "_PAY_GROUP", "component_name": "Pay group", "component_type": "Info", "resolved_amount": 0},
        {"component_code": "BASIC", "component_name": "Basic", "component_type": "Earning",
         "resolved_amount": float(D(str(gross)) * D("0.6"))},
        {"component_code": "HRA", "component_name": "HRA", "component_type": "Earning",
         "resolved_amount": float(D(str(gross)) * D("0.4"))},
        {"component_code": "MONTHLY_CTC", "component_name": "Monthly CTC", "component_type": "Info",
         "resolved_amount": 99999},
    ]
    for code, name, ctype, amount in (("PF_EE", "Employee PF", "Deduction", pf), ("ESI_EE", "Employee ESI",
                                      "Deduction", esi), ("TDS", "Income tax (TDS)", "Deduction", tds),
                                      ("PT", "Professional tax", "Deduction", pt),
                                      ("PF_ER", "Employer PF", "EmployerCost", pf_er),
                                      ("ESI_ER", "Employer ESI", "EmployerCost", esi_er)):
        if amount:
            breakdown.append({"component_code": code, "component_name": name, "component_type": ctype,
                              "resolved_amount": amount})
    deductions = D(str(pf)) + D(str(esi)) + D(str(tds)) + D(str(pt))
    line = PayrollRunLineItem(payroll_run_id=run.id, employee_id=emp.id, employee_snapshot={},
                              gross_earnings=gross, total_deductions=float(deductions),
                              net_pay=float(D(str(gross)) - deductions), pf_wages=pf_wages, esi_wages=esi_wages,
                              paid_days=paid, lop_days=lop, status=status, computation_breakdown=breakdown)
    db.add(line)
    db.commit()
    return line


def emp(db, code, first, last=None, **fields):
    employee = make_employee(db, code, first=first)
    employee.last_name = last
    for key, value in fields.items():
        setattr(employee, key, value)
    db.commit()
    return employee


def sheet_rows(content: bytes, sheet: str):
    wb = load_workbook(io.BytesIO(content))
    return [list(r) for r in wb[sheet].iter_rows(values_only=True)]


def header_index(rows, first_header):
    return next(i for i, r in enumerate(rows) if r and r[0] == first_header)


def audit_actions(db):
    return [a.action for a in db.query(AuditLog).order_by(AuditLog.id) if a.action.startswith("report.")]


# --- PF ECR ---------------------------------------------------------------------

RATES = PFRates(D("0.12"), D("0.0833"), D("0.0367"), D("15000"), D("15000"), True)


def test_epf_wages_follow_the_deducted_pf():
    assert epf_wages_for(D("20000"), D("1800"), RATES) == (D("15000"), True)
    assert epf_wages_for(D("20000"), D("2400"), RATES) == (D("20000"), True)
    assert epf_wages_for(D("57008"), D("3000"), RATES) == (D("25000"), True)
    assert epf_wages_for(None, D("1200"), RATES) == (D("10000"), False)
    assert epf_wages_for(D("10000"), D("3000"), RATES)[1] is False


def test_ecr_file_lines_and_math(client, db_session, payroll):
    a = emp(db_session, "E1", "Asha", "Kumar", uan_number="100000000001", date_of_birth=date(1990, 1, 1))
    b = emp(db_session, "E2", "Bala", uan_number="100000000002", date_of_birth=date(1985, 6, 1))
    old = emp(db_session, "E3", "Chitra", uan_number="100000000003", date_of_birth=date(1967, 5, 1))
    odd = emp(db_session, "E4", "Dev", uan_number="100000000004", date_of_birth=date(1995, 3, 3))
    no_pf = emp(db_session, "E5", "Esha", uan_number="100000000005")
    no_uan = emp(db_session, "E6", "Farah", date_of_birth=date(1991, 1, 1))
    bad_uan = emp(db_session, "E7", "Gopi", uan_number="12345", date_of_birth=date(1991, 1, 1))

    run = make_run(db_session, payroll, payroll["ho"], date(2026, 9, 1), date(2026, 9, 30))
    add_line(db_session, run, a, 25000, pf=1800, pf_wages=20000, lop=1.5)
    add_line(db_session, run, b, 30000, pf=2400, pf_wages=20000)
    add_line(db_session, run, old, 12000, pf=1200, pf_wages=10000)
    add_line(db_session, run, odd, 12345.5, pf=1481.46, pf_wages=12345.5)
    add_line(db_session, run, no_pf, 9000)
    add_line(db_session, run, no_uan, 10000, pf=1200, pf_wages=10000)
    add_line(db_session, run, bad_uan, 10000, pf=1200, pf_wages=10000)
    cancelled = make_run(db_session, payroll, payroll["site"], date(2026, 9, 1), date(2026, 9, 30), "Cancelled")
    add_line(db_session, cancelled, no_pf, 50000, pf=1800, pf_wages=50000)

    response = client.get(f"{API}/reports/pf-ecr.txt", params={"month": "2026-09"})
    assert response.status_code == 200, response.text
    assert response.headers["content-disposition"] == 'attachment; filename="PF_ECR_2026-09.txt"'
    lines = response.text.strip("\n").split("\n")
    assert lines[0] == "100000000001#~#ASHA KUMAR#~#25000#~#15000#~#15000#~#15000#~#1800#~#1250#~#550#~#2#~#0"
    assert lines[1] == "100000000002#~#BALA#~#30000#~#20000#~#15000#~#15000#~#2400#~#1250#~#1150#~#0#~#0"
    assert lines[2] == "100000000003#~#CHITRA#~#12000#~#10000#~#0#~#10000#~#1200#~#0#~#1200#~#0#~#0"
    assert lines[3] == "100000000004#~#DEV#~#12346#~#12346#~#12346#~#12346#~#1481#~#1028#~#453#~#0#~#0"
    assert lines[4] == "#~#FARAH#~#10000#~#10000#~#10000#~#10000#~#1200#~#833#~#367#~#0#~#0"
    assert lines[5].startswith("12345#~#GOPI#~#")
    assert len(lines) == 6
    assert all(len(line.split("#~#")) == 11 for line in lines)

    check = client.get(f"{API}/reports/pf-ecr/check", params={"month": "2026-09"}).json()
    assert check["members"] == 6
    codes = {(p["employee_code"], p["code"]) for p in check["problems"]}
    assert ("E6", "uan_missing") in codes and ("E7", "uan_invalid") in codes
    assert check["error_count"] == 2
    assert any("Aged 59" in p["message"] for p in check["problems"] if p["employee_code"] == "E3")
    assert check["totals"]["epf_contribution"] == 1800 + 2400 + 1200 + 1481 + 1200 + 1200
    assert check["warnings"] == []


def test_ecr_uses_approved_runs_and_flags_calculated(client, db_session, payroll):
    a = emp(db_session, "E1", "Asha", uan_number="100000000001", date_of_birth=date(1990, 1, 1))
    approved = make_run(db_session, payroll, payroll["ho"], date(2026, 9, 1), date(2026, 9, 30), "Approved")
    add_line(db_session, approved, a, 20000, pf=1800, pf_wages=15000)
    redo = make_run(db_session, payroll, payroll["ho"], date(2026, 9, 1), date(2026, 9, 30), "Calculated")
    add_line(db_session, redo, a, 40000, pf=1800, pf_wages=30000)
    site = make_run(db_session, payroll, payroll["site"], date(2026, 9, 1), date(2026, 9, 30), "Calculated")
    add_line(db_session, site, a, 1000, pf=120, pf_wages=1000)

    check = client.get(f"{API}/reports/pf-ecr/check", params={"month": "2026-09"}).json()
    row = check["rows"][0]
    assert row["gross_wages"] == 21000 and row["epf_contribution"] == 1920
    assert any(f"Run #{redo.id}" in w and "left out" in w for w in check["warnings"])
    assert any(f"Run #{site.id}" in w and "not yet approved" in w for w in check["warnings"])


def test_build_member_age_boundary(db_session, payroll):
    turning = emp(db_session, "E1", "Asha", uan_number="100000000001", date_of_birth=date(1968, 9, 15))
    run = make_run(db_session, payroll, payroll["ho"], date(2026, 9, 1), date(2026, 9, 30))
    add_line(db_session, run, turning, 15000, pf=1800, pf_wages=15000)
    pay = collect_pay(db_session, [run], Filters())[0]
    member, _ = build_member(pay, D("1800"), RATES, date(2026, 9, 1))
    assert member.eps_contribution == 1250
    member, notes = build_member(pay, D("1800"), RATES, date(2026, 10, 1))
    assert member.eps_wages == 0 and member.eps_contribution == 0 and member.epf_eps_difference == 1800
    assert notes and "Aged 58" in notes[0]


# --- ESI ------------------------------------------------------------------------

def test_esi_rows_reason_codes_and_filters(client, db_session, payroll):
    chennai, madurai = make_location(db_session, "Chennai"), make_location(db_session, "Madurai")
    a = emp(db_session, "E1", "Asha", esi_number="1100000001", esi_applicable=True, work_location_id=chennai.id)
    leaver = emp(db_session, "E2", "Bala", esi_number="1100000002", esi_applicable=True,
                 date_of_leaving=date(2026, 9, 20), work_location_id=chennai.id)
    zero = emp(db_session, "E3", "Chitra", esi_number="11000003", esi_applicable=True, work_location_id=madurai.id)
    missing = emp(db_session, "E4", "Dev", esi_applicable=True, work_location_id=madurai.id)
    high = emp(db_session, "E5", "Esha", esi_number="1100000005", esi_applicable=True, work_location_id=chennai.id)
    no_esi = emp(db_session, "E6", "Farah", esi_number="1100000006", work_location_id=chennai.id)

    ho = make_run(db_session, payroll, payroll["ho"], date(2026, 9, 1), date(2026, 9, 30))
    add_line(db_session, ho, a, 18000.4, esi=135.01, esi_er=585.02, esi_wages=18000.4, paid=30)
    add_line(db_session, ho, leaver, 12000, esi=90, esi_er=390, esi_wages=12000, paid=20)
    add_line(db_session, ho, high, 22000, esi=165, esi_wages=22000, paid=30)
    add_line(db_session, ho, no_esi, 30000)
    site = make_run(db_session, payroll, payroll["site"], date(2026, 9, 1), date(2026, 9, 30))
    add_line(db_session, site, zero, 500, esi=4, esi_wages=500, paid=0, lop=30)
    add_line(db_session, site, missing, 9000, esi=68, paid=26)

    response = client.get(f"{API}/reports/esi.xlsx", params={"month": "2026-09"})
    assert response.status_code == 200, response.text
    rows = sheet_rows(response.content, "Sheet1")
    assert rows[0][0] == "IP Number (10 Digits)" and len(rows[0]) == 6
    data = {r[1]: r for r in rows[1:]}
    assert set(data) == {"ASHA", "BALA", "CHITRA", "DEV", "ESHA"}
    assert data["ASHA"] == ["1100000001", "ASHA", 30, 18000, 0, None]
    assert data["BALA"] == ["1100000002", "BALA", 20, 12000, 2, "20/09/2026"]
    assert data["CHITRA"][2:5] == [0, 500, 1]
    assert data["DEV"][3] == 9000
    codes = sheet_rows(response.content, "Reason codes")
    assert codes[0][0] == "Reason code" and len(codes) == 15

    check = client.get(f"{API}/reports/esi/check", params={"month": "2026-09"}).json()
    problems = {(p["employee_code"], p["code"]) for p in check["problems"]}
    assert problems == {("E3", "ip_invalid"), ("E4", "ip_missing"), ("E5", "above_ceiling")}
    assert check["totals"]["wages"] == 18000 + 12000 + 500 + 9000 + 22000

    by_group = client.get(f"{API}/reports/esi/check",
                          params={"month": "2026-09", "pay_group_id": payroll["site"].id}).json()
    assert sorted(r["employee_code"] for r in by_group["rows"]) == ["E3", "E4"]
    by_location = client.get(f"{API}/reports/esi/check",
                             params={"month": "2026-09", "work_location_id": chennai.id}).json()
    assert sorted(r["employee_code"] for r in by_location["rows"]) == ["E1", "E2", "E5"]


# --- TDS 24Q --------------------------------------------------------------------

def test_tds_24q_quarter_sheets_and_pan_checks(client, db_session, payroll):
    a = emp(db_session, "E1", "Asha", pan_number="ABCDE1234F")
    b = emp(db_session, "E2", "Bala")
    c = emp(db_session, "E3", "Chitra", pan_number="ABC123")
    for month, pay in ((10, date(2026, 11, 1)), (11, date(2026, 12, 1))):
        last = date(2026, month, 30 if month == 11 else 31)
        run = make_run(db_session, payroll, payroll["ho"], date(2026, month, 1), last, pay_date=pay)
        add_line(db_session, run, a, 100000, tds=5000)
        add_line(db_session, run, b, 90000, tds=4000)
        add_line(db_session, run, c, 30000)
    run = make_run(db_session, payroll, payroll["ho"], date(2026, 12, 1), date(2026, 12, 31), "Calculated")
    add_line(db_session, run, c, 80000, tds=1000)

    check = client.get(f"{API}/reports/tds-24q/check", params={"financial_year": "2026-27", "quarter": 3})
    assert check.status_code == 200, check.text
    body = check.json()
    assert "ABCDE1234F" not in check.text
    assert {(p["employee_code"], p["code"]) for p in body["problems"]} == {("E2", "pan_missing"),
                                                                           ("E3", "pan_invalid")}
    assert body["totals"] == {"deductee_rows": 5, "amount_paid": 460000.0, "tds": 19000.0}
    assert [s["tds"] for s in body["summary"]] == [9000.0, 9000.0, 1000.0]
    assert [s["salary_paid"] for s in body["summary"]] == [220000.0, 220000.0, 80000.0]
    assert any("not yet approved" in w for w in body["warnings"])

    response = client.get(f"{API}/reports/tds-24q.xlsx", params={"financial_year": "2026-27", "quarter": 3})
    assert response.status_code == 200
    wb = load_workbook(io.BytesIO(response.content))
    assert wb.sheetnames == ["Deductee details", "Summary"]
    rows = sheet_rows(response.content, "Deductee details")
    assert "not the FVU file" in rows[1][0]
    h = header_index(rows, "Month")
    header = rows[h]
    pan_col, tds_col, date_col = header.index("PAN"), header.index("Tax deducted (incl. surcharge and cess)"), \
        header.index("Date of payment/credit")
    body_rows = rows[h + 1:-1]
    assert sorted(r[pan_col] for r in body_rows) == ["ABCDE1234F", "ABCDE1234F", "PANINVALID", "PANNOTAVBL",
                                                     "PANNOTAVBL"]
    assert all(r[header.index("Section")] == "192" and r[header.index("Section code (RPU)")] == "92B"
               for r in body_rows)
    assert body_rows[0][date_col].date() == date(2026, 11, 1)
    assert rows[-1][0] == "Total" and rows[-1][tds_col] == 19000
    log = db_session.query(AuditLog).filter(AuditLog.action == "report.download_tds_24q").one()
    assert "full PAN" in log.summary and "ABCDE1234F" not in (log.summary + str(log.details))

    bad = client.get(f"{API}/reports/tds-24q/check", params={"financial_year": "2026-28", "quarter": 3})
    assert bad.status_code == 422
    assert client.get(f"{API}/reports/tds-24q/check",
                      params={"financial_year": "2026-27", "quarter": 5}).status_code == 422


def test_tds_24q_q4_annexure(client, db_session, payroll):
    new = emp(db_session, "E1", "Asha", pan_number="ABCDE1234F", date_of_joining=date(2020, 1, 1))
    old = emp(db_session, "E2", "Bala", date_of_joining=date(2026, 6, 10))
    db_session.add(EmployeeTaxDeclaration(employee_id=old.id, financial_year="2026-27", regime_choice="Old",
                                          declared_investments={}, previous_employer_income=100000,
                                          previous_employer_tds=5000, old_regime_deductions=150000))
    db_session.commit()
    april = make_run(db_session, payroll, payroll["ho"], date(2026, 4, 1), date(2026, 4, 30))
    add_line(db_session, april, new, 600000, tds=10000)
    jan = make_run(db_session, payroll, payroll["ho"], date(2027, 1, 1), date(2027, 1, 31))
    add_line(db_session, jan, new, 900000, tds=20000)
    add_line(db_session, jan, old, 500000)

    response = client.get(f"{API}/reports/tds-24q.xlsx", params={"financial_year": "2026-27", "quarter": 4})
    assert response.status_code == 200, response.text
    wb = load_workbook(io.BytesIO(response.content))
    assert wb.sheetnames == ["Deductee details", "Summary", "Salary details (Annexure II)"]
    rows = sheet_rows(response.content, "Salary details (Annexure II)")
    assert "not the FVU file" in rows[1][0]
    h = header_index(rows, "Employee code")
    header = rows[h]
    by_code = {r[0]: dict(zip(header, r)) for r in rows[h + 1:-1]}
    a = by_code["E1"]
    assert a["Tax regime"] == "New" and a["Gross salary (this employer)"] == 1500000
    assert a["Standard deduction u/s 16(ia)"] == 75000 and a["Taxable income"] == 1425000
    assert a["Tax on total income"] == 93750 and a["Health and education cess"] == 3750
    assert a["Tax payable"] == 97500 and a["TDS deducted by this employer in the year"] == 30000
    assert a["Shortfall (+) / excess (-)"] == 67500
    b = by_code["E2"]
    assert b["PAN"] == "PANNOTAVBL" and b["Tax regime"] == "Old"
    assert b["Gross total salary"] == 600000 and b["Taxable income"] == 400000
    assert b["Rebate u/s 87A (incl. marginal relief)"] == 7500 and b["Tax payable"] == 0
    assert b["Total TDS"] == 5000 and b["Employed from"].date() == date(2026, 6, 10)

    check = client.get(f"{API}/reports/tds-24q/check", params={"financial_year": "2026-27", "quarter": 4}).json()
    assert check["annexure_rows"] == 2 and check["totals"]["tds"] == 20000.0
    assert [p["code"] for p in check["problems"]] == ["pan_missing"]


# --- Payroll summary --------------------------------------------------------------

def test_payroll_summary_page_data_and_excel(client, db_session, payroll):
    ops, accounts = make_department(db_session, "OPS"), make_department(db_session, "ACC")
    a = emp(db_session, "E1", "Asha", department_id=ops.id)
    b = emp(db_session, "E2", "Bala", department_id=accounts.id)
    c = emp(db_session, "E3", "Chitra", department_id=ops.id)
    sep = make_run(db_session, payroll, payroll["ho"], date(2026, 9, 1), date(2026, 9, 30))
    add_line(db_session, sep, a, 20000, pf=1800, pf_er=1950)
    add_line(db_session, sep, b, 30000, tds=1000)
    oct_ho = make_run(db_session, payroll, payroll["ho"], date(2026, 10, 1), date(2026, 10, 31))
    add_line(db_session, oct_ho, a, 22000, pf=1800, pf_er=1950, esi=10, esi_er=40)
    add_line(db_session, oct_ho, b, 30000, tds=1500, pt=200)
    add_line(db_session, oct_ho, c, 99999, status="Excluded")
    oct_site = make_run(db_session, payroll, payroll["site"], date(2026, 10, 1), date(2026, 10, 31))
    add_line(db_session, oct_site, c, 10000)

    data = client.get(f"{API}/reports/payroll-summary", params={"month": "2026-10"}).json()
    t = data["totals"]
    assert t["headcount"] == 3 and t["gross"] == 62000.0
    assert t["deductions"] == 3510.0 and t["net"] == 58490.0
    assert t["employer_cost"] == 1990.0 and t["tds"] == 1500.0 and t["pt"] == 200.0
    assert t["pf_employee"] == 1800.0 and t["pf"] == 3750.0 and t["esi"] == 50.0
    assert data["previous"]["totals"]["gross"] == 50000.0
    assert data["change_pct"]["gross"] == 24.0
    groups = {g["name"]: g for g in data["by_pay_group"]}
    assert groups["Head Office"]["headcount"] == 2 and groups["Site"]["net"] == 10000.0
    assert groups["Site"]["previous_net"] is None and groups["Head Office"]["change_net_pct"] is not None
    departments = {d["name"]: d for d in data["by_department"]}
    assert departments["Ops"]["gross"] == 32000.0 and departments["Acc"]["headcount"] == 1

    response = client.get(f"{API}/reports/payroll-summary.xlsx", params={"month": "2026-10"})
    assert response.status_code == 200
    rows = sheet_rows(response.content, "Employees")
    h = header_index(rows, "Employee code")
    header = rows[h]
    assert "Basic (BASIC)" in header and "Employee PF (PF_EE)" in header and "Employer PF (PF_ER)" in header
    assert not any("MONTHLY_CTC" in str(x) or "_PAY_GROUP" in str(x) for x in header)
    assert header.index("Basic (BASIC)") < header.index("Gross earnings") < header.index("Employee PF (PF_EE)") \
        < header.index("Net pay") < header.index("Employer PF (PF_ER)")
    assert len(rows) - h - 2 == 3
    total = rows[-1]
    assert total[0] == "Total" and total[header.index("Net pay")] == 58490
    assert total[header.index("Basic (BASIC)")] == pytest.approx(37200)
    groups_sheet = sheet_rows(response.content, "By pay group")
    gh = header_index(groups_sheet, "Pay group")
    assert [r[0] for r in groups_sheet[gh + 1:]] == ["Head Office", "Site", "Total"]
    dept_sheet = sheet_rows(response.content, "By department")
    dh = header_index(dept_sheet, "Department")
    assert [r[0] for r in dept_sheet[dh + 1:]] == ["Acc", "Ops", "Total"]

    by_run = client.get(f"{API}/reports/payroll-summary.xlsx", params={"run_id": oct_site.id})
    assert by_run.status_code == 200
    assert len(sheet_rows(by_run.content, "Employees")) - header_index(
        sheet_rows(by_run.content, "Employees"), "Employee code") - 2 == 1
    assert client.get(f"{API}/reports/payroll-summary.xlsx", params={"run_id": 999}).status_code == 404
    assert client.get(f"{API}/reports/payroll-summary", params={"month": "2026-13"}).status_code == 422


# --- Attendance and leave -------------------------------------------------------

def test_attendance_report_totals_and_filters(client, db_session, payroll):
    a, b = emp(db_session, "E1", "Asha"), emp(db_session, "E2", "Bala")
    db_session.add_all([
        AttendanceMonthResult(employee_id=a.id, month="2026-10", pay_group_id=payroll["ho"].id, status="SENT",
                              lop_days=2, present_days=22, paid_leave_days=1,
                              totals={"calendar_days": 31, "working_days": 25, "present_days": 22, "total_lop": 2,
                                      "absent_lop": 1.5, "late_lop": 0.5, "paid_leave_days": 1,
                                      "paid_leave_by_type": {"CL": 1}}),
        AttendanceMonthResult(employee_id=b.id, month="2026-10", pay_group_id=payroll["site"].id,
                              lop_days=1, present_days=24, paid_leave_days=0,
                              totals={"calendar_days": 31, "working_days": 25, "present_days": 24, "total_lop": 1}),
    ])
    db_session.commit()
    response = client.get(f"{API}/reports/attendance-lop.xlsx", params={"month": "2026-10"})
    assert response.status_code == 200, response.text
    rows = sheet_rows(response.content, "Attendance & LOP")
    h = header_index(rows, "Employee code")
    header = rows[h]
    assert [r[0] for r in rows[h + 1:]] == ["E1", "E2", "Total"]
    assert rows[-1][header.index("Total LOP")] == 3
    assert rows[-1][header.index("Present days")] == 46
    assert rows[h + 1][header.index("Paid leave by type")] == "CL 1"
    assert rows[h + 1][header.index("Status")] == "Sent to payroll"
    ws = load_workbook(io.BytesIO(response.content))["Attendance & LOP"]
    assert ws.freeze_panes == f"C{h + 2}"

    filtered = client.get(f"{API}/reports/attendance-lop.xlsx",
                          params={"month": "2026-10", "pay_group_id": payroll["site"].id})
    rows = sheet_rows(filtered.content, "Attendance & LOP")
    assert [r[0] for r in rows[header_index(rows, "Employee code") + 1:]] == ["E2", "Total"]


def test_leave_register_applications_and_balances(client, db_session):
    types = seed_types(db_session)
    a = emp(db_session, "E1", "Asha")
    hr = make_user(db_session, "hr2", role="HR")
    db_session.add_all([
        LeaveApplication(employee_id=a.id, leave_type_id=types["CL"].id, from_date=date(2027, 1, 5),
                         to_date=date(2027, 1, 6), days=D("2"), status="APPROVED", hr_action_by=hr.id,
                         hr_action_at=datetime(2027, 1, 2, tzinfo=timezone.utc)),
        LeaveApplication(employee_id=a.id, leave_type_id=types["SL"].id, from_date=date(2027, 1, 20),
                         to_date=date(2027, 1, 20), days=D("1"), status="PENDING_HR"),
        LeaveApplication(employee_id=a.id, leave_type_id=types["SL"].id, from_date=date(2027, 3, 1),
                         to_date=date(2027, 3, 1), days=D("1"), status="APPROVED"),
    ])
    year = leave_year_for(db_session, date(2027, 1, 31))
    db_session.add_all([
        LeaveLedger(employee_id=a.id, leave_type_id=types["CL"].id, leave_year=year, entry_type="CREDIT",
                    days=D("12"), created_at=datetime(2027, 1, 1, tzinfo=timezone.utc)),
        LeaveLedger(employee_id=a.id, leave_type_id=types["CL"].id, leave_year=year, entry_type="LEAVE_DEBIT",
                    days=D("-2"), created_at=datetime(2027, 1, 2, tzinfo=timezone.utc)),
    ])
    db_session.commit()
    response = client.get(f"{API}/reports/leave-register.xlsx",
                          params={"date_from": "2027-01-01", "date_to": "2027-01-31"})
    assert response.status_code == 200, response.text
    rows = sheet_rows(response.content, "Applications")
    h = header_index(rows, "Employee code")
    header = rows[h]
    body = rows[h + 1:-1]
    assert [(r[header.index("Leave type")], r[header.index("Status")]) for r in body] == [
        ("CL", "Approved"), ("SL", "Pending with HR")]
    assert body[0][header.index("Approved/decided by")] == "hr2"
    assert rows[-1][header.index("Days")] == 3
    balances = sheet_rows(response.content, "Balances")
    bh = header_index(balances, "Employee code")
    bheader = balances[bh]
    cl = next(r for r in balances[bh + 1:] if r[bheader.index("Leave type")] == "CL")
    assert cl[bheader.index("Credited")] == 12 and cl[bheader.index("Used")] == 2 and cl[bheader.index("Balance")] == 10
    assert client.get(f"{API}/reports/leave-register.xlsx",
                      params={"date_from": "2027-02-01", "date_to": "2027-01-01"}).status_code == 422


# --- Bank reconciliation -------------------------------------------------------------

def test_bank_reconciliation_flags_and_masks(client, db_session, payroll):
    people = [emp(db_session, f"E{i}", name) for i, name in enumerate(("Asha", "Bala", "Chitra", "Dev", "Esha"), 1)]
    numbers = ["123456789012", "223456789012", "323456789012", None, "523456789012"]
    for person, number in zip(people, numbers):
        if number:
            db_session.add(EmployeeBankAccount(employee_id=person.id, bank_name="ICICI", account_holder_name="X",
                                               account_number=number, ifsc_code="ICIC0000123"))
    db_session.commit()
    run = make_run(db_session, payroll, payroll["ho"], date(2026, 9, 1), date(2026, 9, 30))
    lines = [add_line(db_session, run, p, 10000 * i) for i, p in enumerate(people, 1)]
    held = lines[4]
    held.status = "OnHold"
    db_session.commit()
    batch = DisbursementBatch(payroll_run_id=run.id, format_key="generic", file_name="bank.xlsx",
                              total_amount=0, total_employee_count=3, generated_at=datetime.now(timezone.utc),
                              checksum="x", file_path="generated_files/bank.xlsx")
    db_session.add(batch)
    db_session.commit()

    def item(line, number, amount):
        db_session.add(DisbursementBatchItem(disbursement_batch_id=batch.id, payroll_run_line_item_id=line.id,
                                             employee_code="X", beneficiary_name="X", account_number=number,
                                             ifsc_code="ICIC0000123", bank_name="ICICI", amount=amount))

    item(lines[0], "123456789012", 10000)
    item(lines[1], "123456789012", 19000)
    item(held, "523456789012", 50000)
    db_session.commit()

    response = client.get(f"{API}/reports/bank-reconciliation", params={"run_id": run.id})
    assert response.status_code == 200, response.text
    data = response.json()
    issues = {(i["employee_code"], i["issue"]) for i in data["issues"]}
    assert ("E2", "amount_mismatch") in issues
    assert ("E3", "missing_from_file") in issues
    assert ("E4", "no_bank_details") in issues and ("E4", "missing_from_file") in issues
    assert ("E5", "not_payable") in issues
    assert ("E1", "duplicate_account") in issues and ("E2", "duplicate_account") in issues
    assert ("E2", "bank_changed") in issues
    assert data["totals"]["run_net"] == 100000.0 and data["totals"]["file_total"] == 79000.0
    for number in filter(None, numbers):
        assert number not in response.text
    assert "XXXXXXXX9012" in response.text

    xlsx = client.get(f"{API}/reports/bank-reconciliation.xlsx", params={"run_id": run.id})
    assert xlsx.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx.content))
    text = " ".join(str(c) for ws in wb for row in ws.iter_rows(values_only=True) for c in row if c is not None)
    assert all(number not in text for number in filter(None, numbers))
    assert client.get(f"{API}/reports/bank-reconciliation", params={"run_id": 999}).status_code == 404


# --- Data check --------------------------------------------------------------------

def test_employee_data_check(client, db_session, payroll):
    manager = emp(db_session, "M1", "Mani", work_email="m@x.in")
    managed = make_department(db_session, "OPS", manager=manager)
    unmanaged = make_department(db_session, "ACC")
    location = make_location(db_session)
    complete = emp(db_session, "OK1", "Asha", date_of_joining=date(2020, 1, 1), date_of_birth=date(1990, 1, 1),
                   pan_number="ABCDE1234F", work_email="a@x.in", department_id=managed.id,
                   work_location_id=location.id, uan_number="100000000001", pf_applicable=True)
    make_user(db_session, "mani", employee=manager)
    gaps = emp(db_session, "BAD", "Bala", pan_number="BAD", esi_applicable=True, department_id=unmanaged.id)
    twin = emp(db_session, "TWIN", "Chitra", date_of_joining=date(2021, 1, 1))
    pf_only = emp(db_session, "PF1", "Dev", date_of_joining=date(2021, 1, 1))
    for person in (complete, gaps, twin, pf_only):
        db_session.add(EmployeePayProfile(employee_id=person.id, pay_group_id=payroll["ho"].id,
                                          effective_from=date(2020, 1, 1)))
    db_session.add_all([
        EmployeeBankAccount(employee_id=complete.id, bank_name="B", account_holder_name="A",
                            account_number="123456789012", ifsc_code="ICIC0000123"),
        EmployeeBankAccount(employee_id=gaps.id, bank_name="B", account_holder_name="B",
                            account_number="12AB", ifsc_code="BAD"),
        EmployeeBankAccount(employee_id=twin.id, bank_name="B", account_holder_name="C",
                            account_number="123456789012", ifsc_code="ICIC0000123"),
    ])
    db_session.commit()
    first = date.today().replace(day=1)
    run = make_run(db_session, payroll, payroll["ho"], first, first.replace(day=28))
    add_line(db_session, run, pf_only, 10000, pf=1200)
    emp(db_session, "GONE", "Old", status="Inactive")

    response = client.get(f"{API}/employees/data-check")
    assert response.status_code == 200, response.text
    data = response.json()
    by_code = {e["employee_code"]: e for e in data["employees"]}
    assert "GONE" not in by_code and data["summary"]["employees_checked"] == 5
    ok_codes = {i["code"] for i in by_code["OK1"]["issues"]}
    assert ok_codes == {"duplicate_bank_account"}
    bad = {i["code"]: i for i in by_code["BAD"]["issues"]}
    assert {"no_joining_date", "invalid_bank_account", "invalid_ifsc", "invalid_pan", "no_esi_number",
            "department_no_manager", "no_work_location", "no_date_of_birth", "no_email"} <= set(bad)
    assert bad["no_joining_date"]["severity"] == "blocking" and bad["invalid_pan"]["severity"] == "warning"
    assert "TWIN" in next(i for i in by_code["OK1"]["issues"] if i["code"] == "duplicate_bank_account")["detail"]
    pf = {i["code"] for i in by_code["PF1"]["issues"]}
    assert {"no_uan", "no_bank_account", "no_pan", "no_department"} <= pf
    m1 = {i["code"] for i in by_code["M1"]["issues"]}
    assert "no_pay_group" in m1 and "no_joining_date" in m1
    counts = {row["code"]: row["count"] for row in data["summary"]["by_issue"]}
    assert counts["duplicate_bank_account"] == 2
    assert data["summary"]["employees_blocking"] == len([e for e in data["employees"] if e["blocking"]])
    assert "123456789012" not in response.text and "ABCDE1234F" not in response.text

    unmanaged.manager_employee_id = twin.id
    db_session.commit()
    again = {e["employee_code"]: e for e in client.get(f"{API}/employees/data-check").json()["employees"]}
    assert "manager_no_login" in {i["code"] for i in again["BAD"]["issues"]}


# --- Access and activity history ------------------------------------------------------

def test_reports_are_hr_only(client, db_session, payroll):
    person = emp(db_session, "E1", "Asha")
    make_user(db_session, "asha", employee=person)
    headers = bearer(token_for(client, "asha"))
    for path, params in (
        ("/reports/options", {}),
        ("/reports/pf-ecr.txt", {"month": "2026-09"}),
        ("/reports/esi.xlsx", {"month": "2026-09"}),
        ("/reports/tds-24q.xlsx", {"financial_year": "2026-27", "quarter": 3}),
        ("/reports/payroll-summary", {"month": "2026-09"}),
        ("/reports/attendance-lop.xlsx", {"month": "2026-09"}),
        ("/reports/leave-register.xlsx", {"date_from": "2026-09-01", "date_to": "2026-09-30"}),
        ("/reports/bank-reconciliation", {"run_id": 1}),
        ("/employees/data-check", {}),
    ):
        assert client.get(f"{API}{path}", params=params, headers=headers).status_code == 403, path
    assert audit_actions(db_session) == []


def test_every_download_is_recorded(client, db_session, payroll):
    run = make_run(db_session, payroll, payroll["ho"], date(2026, 9, 1), date(2026, 9, 30))
    add_line(db_session, run, emp(db_session, "E1", "Asha", uan_number="100000000001"), 10000, pf=1200)
    for path, params in (
        ("/reports/pf-ecr.txt", {"month": "2026-09"}),
        ("/reports/esi.xlsx", {"month": "2026-09"}),
        ("/reports/tds-24q.xlsx", {"financial_year": "2026-27", "quarter": 2}),
        ("/reports/payroll-summary.xlsx", {"month": "2026-09"}),
        ("/reports/attendance-lop.xlsx", {"month": "2026-09"}),
        ("/reports/leave-register.xlsx", {"date_from": "2026-09-01", "date_to": "2026-09-30"}),
        ("/reports/bank-reconciliation.xlsx", {"run_id": run.id}),
    ):
        assert client.get(f"{API}{path}", params=params).status_code == 200, path
    assert audit_actions(db_session) == [
        "report.download_pf_ecr", "report.download_esi", "report.download_tds_24q",
        "report.download_payroll_summary", "report.download_attendance_lop", "report.download_leave_register",
        "report.download_bank_reconciliation",
    ]
    log = db_session.query(AuditLog).filter(AuditLog.action == "report.download_pf_ecr").one()
    assert log.actor_username == "admin" and log.entity_type == "report" and log.details["members"] == 1
    for path, params in (("/reports/pf-ecr/check", {"month": "2026-09"}), ("/reports/options", {}),
                         ("/reports/payroll-summary", {"month": "2026-09"}), ("/employees/data-check", {})):
        assert client.get(f"{API}{path}", params=params).status_code == 200, path
    assert len(audit_actions(db_session)) == 7


def test_report_options(client, db_session, payroll):
    make_run(db_session, payroll, payroll["ho"], date(2026, 9, 1), date(2026, 9, 30))
    make_run(db_session, payroll, payroll["ho"], date(2027, 1, 1), date(2027, 1, 31), "Calculated")
    make_run(db_session, payroll, payroll["ho"], date(2026, 8, 1), date(2026, 8, 31), "Draft")
    data = client.get(f"{API}/reports/options").json()
    assert data["months"] == ["2027-01", "2026-09"]
    assert data["financial_years"] == ["2026-27"]
    assert {g["name"] for g in data["pay_groups"]} == {"Head Office", "Site"}
