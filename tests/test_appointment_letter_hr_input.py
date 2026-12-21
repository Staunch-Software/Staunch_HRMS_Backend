import base64
import hashlib
from datetime import datetime, timezone
from io import BytesIO

import pytest
from pypdf import PdfReader

from app.models.appointment_letter import AppointmentLetterTemplate, AppointmentLetterVersion
from app.models.user import AdminUser
from app.services.appointment_letter import storage
from app.services.appointment_letter.provisioning import (
    TEMPLATE_CODE,
    TemplateProvisioningError,
    provision_initial_template,
)
from tests.appointment_helpers import FULL_COMPENSATION, FULL_TERMS, complete_employee
from tests.test_appointment_letter_api import _headers

BASE = "/api/v1/appointment-letters"


@pytest.fixture
def hr(seeded_admin):
    return seeded_admin


@pytest.fixture
def provisioned(db_session, hr):
    result = provision_initial_template(db_session, hr)
    db_session.commit()
    return result.template


@pytest.fixture
def staff(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    manager = complete_employee(db_session, "H-MGR", "Manager")
    employee = complete_employee(db_session, "H-EMP", "Asha", reporting_manager_id=manager.id)
    manager_user = AdminUser(username="h-mgr", hashed_password="x", employee_id=manager.id,
                             role="EMPLOYEE", is_active=True)
    db_session.add(manager_user)
    db_session.commit()
    return employee, manager, manager_user


def _body(employee, template, **changes):
    body = {"employee_id": employee.id, "template_id": template.id,
            "compensation": dict(FULL_COMPENSATION), "terms": dict(FULL_TERMS)}
    body.update(changes)
    return body


def test_provisioning_is_idempotent_and_versions_changes(db_session, hr):
    first = provision_initial_template(db_session, hr)
    again = provision_initial_template(db_session, hr)
    assert (first.action, again.action) == ("created", "unchanged")
    assert again.template.id == first.template.id
    assert first.template.status == "APPROVED"
    assert first.template.approved_by_username == hr.username
    changed = provision_initial_template(db_session, hr, content=first.template.content + "\n<!-- v2 -->")
    assert changed.template.version_number == first.template.version_number + 1
    assert db_session.query(AppointmentLetterTemplate).filter_by(template_code=TEMPLATE_CODE).count() == 2


def test_provisioning_requires_active_hr(db_session, hr):
    nobody = AdminUser(username="emp", hashed_password="x", role="EMPLOYEE", is_active=True)
    db_session.add(nobody)
    db_session.flush()
    with pytest.raises(TemplateProvisioningError):
        provision_initial_template(db_session, nobody)
    with pytest.raises(TemplateProvisioningError):
        provision_initial_template(db_session, hr, content="<html>{{ secret() }}</html>")


def test_templates_endpoint_lists_only_approved(client, db_session, hr, provisioned):
    content = "<html>draft</html>"
    db_session.add(AppointmentLetterTemplate(
        template_code="DRAFTY", name="Draft only", version_number=1, content=content,
        content_sha256=hashlib.sha256(content.encode()).hexdigest(), status="DRAFT"))
    db_session.commit()
    listed = client.get(f"{BASE}/templates").json()
    assert [t["id"] for t in listed] == [provisioned.id]
    assert listed[0]["approved_by"] == hr.username


def test_employee_context_reflects_master_and_reports_gaps(client, db_session, staff):
    employee, manager, _ = staff
    data = client.get(f"{BASE}/employees/{employee.id}/context").json()
    assert data["employee"]["employee_code"] == "H-EMP"
    assert data["employee"]["designation"] == "Software Engineer"
    assert data["employee"]["reporting_manager_id"] == manager.id
    assert data["missing_fields"] == []
    assert data["approvers"][0]["id"] == manager.id and data["approvers"][0]["is_reporting_manager"]
    employee.employment_type = None
    db_session.commit()
    data = client.get(f"{BASE}/employees/{employee.id}/context").json()
    assert [m["field"] for m in data["missing_fields"]] == ["employment_type"]


def test_draft_blocked_without_master_data_or_with_bad_compensation(client, db_session, staff, provisioned):
    employee, _, _ = staff
    bad_ctc = _body(employee, provisioned, compensation={**FULL_COMPENSATION, "monthly_total": "1"})
    assert client.post(BASE, json=bad_ctc).status_code == 422
    for bad in ({"basic": "0"}, {"hra": "-5"}, {"special_allowance": "1.234"}, {"employer_esi": "10"}):
        body = _body(employee, provisioned, compensation={**FULL_COMPENSATION, **bad})
        assert client.post(BASE, json=body).status_code == 422, bad
    for field in ("issue_date", "authorized_signatory_name", "authorized_signatory_title"):
        missing_term = _body(employee, provisioned, terms={**FULL_TERMS, field: ""})
        response = client.post(BASE, json=missing_term)
        assert response.status_code == 422, field
        assert field in [problem["field"] for problem in response.json()["detail"]["problems"]]
    employee.designation_id = None
    db_session.commit()
    assert client.post(BASE, json=_body(employee, provisioned)).status_code == 422


@pytest.mark.parametrize("changes,missing", [
    ({}, ("probation_period",)),
    ({}, ("notice_period",)),
    ({}, ("probation_period", "notice_period")),
    ({"probation_period": "", "notice_period": ""}, ()),
    ({"probation_period": None, "notice_period": None}, ()),
    ({"probation_period": "  ", "notice_period": "  "}, ()),
])
def test_draft_accepts_optional_periods(client, staff, provisioned, changes, missing):
    employee, _, _ = staff
    terms = {**FULL_TERMS, **changes}
    for key in missing:
        terms.pop(key)
    response = client.post(BASE, json=_body(employee, provisioned, terms=terms))
    assert response.status_code == 201, response.text


def test_empty_periods_support_preview_generate_and_submit(client, staff, provisioned):
    employee, manager, _ = staff
    terms = {**FULL_TERMS, "probation_period": "", "notice_period": None}
    body = _body(employee, provisioned, terms=terms)
    preview = client.post(f"{BASE}/templates/{provisioned.id}/preview", json={
        "employee_id": employee.id, "compensation": FULL_COMPENSATION, "terms": terms,
    })
    assert preview.status_code == 200, preview.text
    preview_pdf = PdfReader(BytesIO(base64.b64decode(preview.json()["pdf_base64"])))
    preview_text = " ".join(" ".join(page.extract_text().split()) for page in preview_pdf.pages)
    assert "Probation period Notice period" in preview_text
    assert all(value not in preview_text for value in ("Not provided", "None", "null", "undefined"))
    created = client.post(BASE, json=body)
    assert created.status_code == 201, created.text
    version_id = created.json()["id"]
    updated = client.put(f"{BASE}/{version_id}", json=body)
    assert updated.status_code == 200, updated.text
    reader, text = _pdf_text(client, version_id)
    assert reader.pages
    assert "Probation period Notice period" in text
    assert "Not provided" not in text
    assert "None" not in text and "null" not in text and "undefined" not in text
    token = client.get(f"{BASE}/{version_id}/preview").json()["preview_token"]
    submitted = client.post(f"{BASE}/{version_id}/submit", json={
        "manager_employee_id": manager.id, "preview_token": token,
    })
    assert submitted.status_code == 200, submitted.text


def test_draft_snapshot_is_frozen_pdf_has_content_and_duplicates_blocked(client, db_session, staff, provisioned):
    employee, _, _ = staff
    created = client.post(BASE, json=_body(employee, provisioned))
    assert created.status_code == 201, created.text
    version_id = created.json()["id"]
    assert client.post(BASE, json=_body(employee, provisioned)).status_code == 409
    version = db_session.get(AppointmentLetterVersion, version_id)
    assert version.employee_details_snapshot["designation"] == "Software Engineer"
    employee.employment_type = "Contract"
    db_session.commit()
    db_session.refresh(version)
    assert version.employee_details_snapshot["employment_type"] == "Full-time"
    assert version.compensation_snapshot["monthly_total"] == "70000.00"
    assert client.post(f"{BASE}/{version_id}/generate").status_code == 200
    pdf = client.get(f"{BASE}/{version_id}/pdf")
    assert pdf.status_code == 200
    reader = PdfReader(BytesIO(pdf.content))
    text = " ".join(page.extract_text() for page in reader.pages)
    for expected in ("Asha", "H-EMP", "Software Engineer", "Engineering", "Bengaluru",
                     "40000.00", "70000.00", "840000.00", "Cost to Company", "6 months", "60 days"):
        assert expected in text
    assert any("/Image" in str(page["/Resources"]) for page in reader.pages)


def test_submit_approver_policy(client, db_session, staff, provisioned):
    employee, manager, _ = staff
    stranger = complete_employee(db_session, "H-OTHER", "Other")
    db_session.add(AdminUser(username="h-other", hashed_password="x", employee_id=stranger.id,
                             role="EMPLOYEE", is_active=True))
    db_session.commit()
    version_id = client.post(BASE, json=_body(employee, provisioned)).json()["id"]
    client.post(f"{BASE}/{version_id}/generate")
    token = client.get(f"{BASE}/{version_id}/preview").json()["preview_token"]
    submit = f"{BASE}/{version_id}/submit"
    assert client.post(submit, json={"manager_employee_id": stranger.id, "preview_token": token}).status_code == 422
    assert client.post(submit, json={"manager_employee_id": stranger.id, "preview_token": token,
                                     "manager_override_reason": "short"}).status_code == 422
    ok = client.post(submit, json={"manager_employee_id": stranger.id, "preview_token": token,
                                   "manager_override_reason": "Manager is on long leave"})
    assert ok.status_code == 200, ok.text
    actions = [e["action"] for e in client.get(f"{BASE}/{version_id}").json()["events"]]
    assert "APPROVER_EXCEPTION" in actions


def test_submit_blocked_for_incomplete_draft_and_employee_cannot_use_hr_endpoints(client, db_session, staff, provisioned):
    employee, manager, manager_user = staff
    version_id = client.post(BASE, json=_body(employee, provisioned)).json()["id"]
    client.post(f"{BASE}/{version_id}/generate")
    token = client.get(f"{BASE}/{version_id}/preview").json()["preview_token"]
    version = db_session.get(AppointmentLetterVersion, version_id)
    version.employee_details_snapshot = {**version.employee_details_snapshot, "work_location": None}
    db_session.commit()
    blocked = client.post(f"{BASE}/{version_id}/submit", json={"manager_employee_id": manager.id, "preview_token": token})
    assert blocked.status_code == 422
    assert client.get(f"{BASE}/employees/{employee.id}/context", headers=_headers(manager_user)).status_code == 403


def test_payroll_structure_reports_missing_profile_without_zeros(client, db_session, staff):
    employee, _, _ = staff
    data = client.get(f"{BASE}/employees/{employee.id}/payroll-structure").json()
    assert data["status"] == "NO_PAYROLL_PROFILE"
    assert data["fields"] == {}
    assert data["message"]


def test_payroll_classification_keeps_employee_and_employer_contributions_apart():
    from decimal import Decimal
    from types import SimpleNamespace
    from app.services.appointment_letter.payroll_compensation import _classify
    from app.services.payroll_engine.pay_groups.base import DEDUCTION, EARNING, EMPLOYER_COST

    def line(kind, tag, code, amount, label=None):
        return SimpleNamespace(kind=kind, statutory_tag=tag, code=code, label=label or code, amount=Decimal(amount))

    result = SimpleNamespace(lines=[
        line(EARNING, "BASIC", "BASIC", "16800"), line(EARNING, "HRA", "HRA", "7200"),
        line(EARNING, "SPECIAL", "SPL", "6000"),
        line(EMPLOYER_COST, "PF_ER", "PF_ER", "2184"), line(DEDUCTION, "PF_EE", "PF_EE", "2016"),
        line(DEDUCTION, None, "PT", "200", "Professional tax"),
    ])
    amounts, _, other_deductions, _, _ = _classify(result)
    assert amounts["basic"] == Decimal("16800") and amounts["special_allowance"] == Decimal("6000")
    assert amounts["employer_pf"] == Decimal("2184") and amounts["employee_pf"] == Decimal("2016")
    assert [d["name"] for d in other_deductions] == ["Professional tax"]


def test_snapshot_has_address_and_compensation_keeps_payroll_reference(client, db_session, staff, provisioned):
    employee, _, _ = staff
    employee.address_line1 = "12 Test Street"
    employee.city = "Chennai"
    db_session.commit()
    reference = {"as_of": "2026-01-01", "flags": {"pf_applicable": True}, "unexpected": "dropped"}
    body = _body(employee, provisioned)
    body["compensation"].update(source="PAYROLL_PROFILE", payroll_reference=reference)
    created = client.post(BASE, json=body)
    assert created.status_code == 201, created.text
    version = db_session.get(AppointmentLetterVersion, created.json()["id"])
    assert "12 Test Street" in version.employee_details_snapshot["address"]
    kept = version.compensation_snapshot["payroll_reference"]
    assert kept["as_of"] == "2026-01-01" and "unexpected" not in kept
    assert version.compensation_snapshot["source"] == "PAYROLL_PROFILE"


def test_template_preview_renders_unsaved_values_without_saving(client, db_session, staff, provisioned):
    employee, _, _ = staff
    before = db_session.query(AppointmentLetterVersion).count()
    response = client.post(f"{BASE}/templates/{provisioned.id}/preview", json={
        "employee_id": employee.id, "compensation": dict(FULL_COMPENSATION), "terms": dict(FULL_TERMS)})
    assert response.status_code == 200, response.text
    reader = PdfReader(BytesIO(base64.b64decode(response.json()["pdf_base64"])))
    text = " ".join(page.extract_text() for page in reader.pages)
    assert "Software Engineer" in text and "70000.00" in text
    assert db_session.query(AppointmentLetterVersion).count() == before


FIXED_CLAUSE_HEADINGS = [
    "1. Appointment and Designation", "2. Place of Work", "3. Probation and Confirmation",
    "4. Working Hours and Attendance", "5. Compensation and Benefits", "6. Leave and Holidays",
    "7. Duties and Responsibilities", "8. Confidentiality and Non-Disclosure",
    "9. Company Property and Information Security", "10. Intellectual Property Rights",
    "11. Code of Conduct and Disciplinary Matters", "12. Conflict of Interest and Outside Employment",
    "13. Termination and Notice Period", "14. Company Policies and Amendments",
    "15. Employee Declaration", "16. Acceptance of Appointment",
]


def _pdf_text(client, version_id):
    assert client.post(f"{BASE}/{version_id}/generate").status_code == 200
    reader = PdfReader(BytesIO(client.get(f"{BASE}/{version_id}/pdf").content))
    return reader, " ".join(" ".join(page.extract_text().split()) for page in reader.pages)


def test_fixed_clauses_render_in_order_with_separate_escaped_additional_conditions(client, db_session, staff, provisioned):
    employee, _, _ = staff
    body = _body(employee, provisioned)
    body["terms"].pop("terms_and_conditions")
    body["terms"]["other_conditions"] = "Relocation allowance <b>agreed</b> & noted\nSecond condition"
    version_id = client.post(BASE, json=body).json()["id"]
    _, text = _pdf_text(client, version_id)
    positions = [text.find(heading) for heading in FIXED_CLAUSE_HEADINGS]
    assert all(p >= 0 for p in positions) and positions == sorted(positions)
    assert "Your employment is governed by this letter" in text
    extra = text.find("Additional Conditions")
    assert extra > positions[-1]
    assert "<b>agreed</b> & noted" in text and "Second condition" in text
    assert text.find("Acknowledgement and acceptance") > extra


def test_letter_without_additional_conditions_has_no_additional_section(client, db_session, staff, provisioned):
    employee, _, _ = staff
    body = _body(employee, provisioned)
    body["terms"].pop("terms_and_conditions")
    version_id = client.post(BASE, json=body).json()["id"]
    _, text = _pdf_text(client, version_id)
    assert "16. Acceptance of Appointment" in text
    assert "Additional Conditions" not in text


def test_fixed_clauses_cannot_be_supplied_or_overridden_by_payload(client, db_session, staff, provisioned):
    employee, _, _ = staff
    body = _body(employee, provisioned)
    body["terms"].update(fixed_clauses=["Injected clause"], clauses="Injected clause", work_location="Elsewhere")
    created = client.post(BASE, json=body)
    assert created.status_code == 201, created.text
    version = db_session.get(AppointmentLetterVersion, created.json()["id"])
    assert not {"fixed_clauses", "clauses"} & set(version.employment_terms_snapshot)
    _, text = _pdf_text(client, version.id)
    assert "Injected clause" not in text
    assert "Appointment and Designation" in version.template_content_snapshot


def test_long_additional_conditions_paginate_and_keep_signatures_readable(client, db_session, staff, provisioned):
    employee, _, _ = staff
    body = _body(employee, provisioned)
    body["terms"]["other_conditions"] = "\n".join(f"Condition number {i} with some explanatory wording." for i in range(1, 160))
    assert len(body["terms"]["other_conditions"]) < 10000
    version_id = client.post(BASE, json=body).json()["id"]
    reader, text = _pdf_text(client, version_id)
    assert len(reader.pages) >= 4
    assert "Condition number 159" in text
    assert "Authorized signatory" in text and "Acknowledgement and acceptance" in text
    from app.services.appointment_letter.hr_input import AppointmentLetterValidationError, normalize_terms
    with pytest.raises(AppointmentLetterValidationError):
        normalize_terms({**FULL_TERMS, "other_conditions": "x" * 10001})


def test_legacy_terms_and_conditions_still_render_as_additional_conditions(client, db_session, staff, provisioned):
    employee, _, _ = staff
    version_id = client.post(BASE, json=_body(employee, provisioned)).json()["id"]
    _, text = _pdf_text(client, version_id)
    assert "Synthetic terms" in text and "Additional Conditions" in text


def test_new_template_version_does_not_change_existing_letter_wording(client, db_session, staff, provisioned, hr):
    employee, _, _ = staff
    version_id = client.post(BASE, json=_body(employee, provisioned)).json()["id"]
    original = provisioned.content
    amended = original.replace("Your initial place of work is stated", "Your NEW-WORDING place of work is stated")
    assert amended != original
    newer = provision_initial_template(db_session, hr, content=amended)
    db_session.commit()
    assert newer.template.version_number == provisioned.version_number + 1
    version = db_session.get(AppointmentLetterVersion, version_id)
    assert version.template_content_snapshot == original
    _, text = _pdf_text(client, version_id)
    assert "Your initial place of work is stated" in text and "NEW-WORDING" not in text

# --- historical pay profile selection and PF/ESI applicability --------------------------------

def _chennai_profile(db, employee, effective_from, effective_to=None, **flags):
    from app.db.seed.pay_groups_seed import seed_pay_groups
    from app.models.pay_group import EmployeePayProfile, PayGroup
    seed_pay_groups(db)
    group = db.query(PayGroup).filter_by(code="CHENNAI_HO").one()
    profile = EmployeePayProfile(employee_id=employee.id, pay_group_id=group.id, monthly_salary=30000, extra={},
                                 effective_from=effective_from, effective_to=effective_to, **flags)
    db.add(profile)
    db.commit()
    return profile


def _structure(client, employee, **params):
    return client.get(f"{BASE}/employees/{employee.id}/payroll-structure", params=params).json()


def test_profile_in_force_on_the_date_is_used(client, db_session, staff):
    from datetime import date
    employee, _, _ = staff
    employee.date_of_joining = date(2025, 11, 10)
    old = _chennai_profile(db_session, employee, date(2025, 1, 1), date(2026, 8, 31))
    _chennai_profile(db_session, employee, date(2026, 9, 1))
    data = _structure(client, employee)
    assert data["status"] == "OK" and data["profile"]["id"] == old.id
    assert data["confirmation"] is None


def test_later_profile_is_never_silently_used_for_an_earlier_date(client, db_session, staff):
    from datetime import date
    employee, _, _ = staff
    employee.date_of_joining = date(2025, 11, 10)
    later = _chennai_profile(db_session, employee, date(2026, 9, 1))
    data = _structure(client, employee)
    assert data["status"] == "NO_PROFILE_ON_DATE"
    assert data["fields"] == {} and "profile" not in data
    assert [c["id"] for c in data["candidates"]] == [later.id]
    assert data["candidates"][0]["relation"] == "AFTER_DATE"
    assert _structure(client, employee, as_of="2026-09-02")["profile"]["id"] == later.id


def test_hr_confirmed_profile_is_calculated_flagged_and_frozen_in_the_draft(client, db_session, staff, provisioned):
    from datetime import date
    employee, _, _ = staff
    employee.date_of_joining = date(2025, 11, 10)
    later = _chennai_profile(db_session, employee, date(2026, 9, 1), pf_applicable=True, esi_applicable=False)
    data = _structure(client, employee, profile_id=later.id)
    assert data["status"] == "OK" and data["confirmation"]["confirmed_profile_id"] == later.id
    assert data["confirmation"]["profile_in_force_on_requested_date"] is False
    assert any("was not in force" in w for w in data["warnings"])

    body = _body(employee, provisioned)
    body["compensation"] = {**body["compensation"], **data["fields"], "source": "PAYROLL_PROFILE",
                            "payroll_reference": {"as_of": data["as_of"], "profile": data["profile"],
                                                  "confirmation": data["confirmation"], "flags": {"pf_applicable": False}}}
    created = client.post(BASE, json=body)
    assert created.status_code == 201, created.text
    reference = db_session.get(AppointmentLetterVersion, created.json()["id"]).compensation_snapshot["payroll_reference"]
    assert reference["confirmation"]["confirmed_profile_id"] == later.id
    assert reference["flags"] == {"pf_applicable": True, "esi_applicable": False}

    later.monthly_salary = 99999
    db_session.commit()
    snapshot = db_session.get(AppointmentLetterVersion, created.json()["id"]).compensation_snapshot
    assert snapshot["basic"] == data["fields"]["basic"]


def test_confirming_another_employees_profile_is_rejected(client, db_session, staff):
    from datetime import date
    employee, manager, _ = staff
    foreign = _chennai_profile(db_session, manager, date(2025, 1, 1))
    data = _structure(client, employee, profile_id=foreign.id)
    assert data["status"] == "CALCULATION_ERROR" and data["fields"] == {}


@pytest.mark.parametrize("master,override,expected", [
    (True, None, True), (False, None, False), (False, True, True), (True, False, False)])
def test_pf_and_esi_flags_follow_the_payroll_resolution(client, db_session, staff, master, override, expected):
    from datetime import date
    employee, _, _ = staff
    employee.date_of_joining = date(2025, 1, 1)
    employee.pf_applicable = master
    employee.esi_applicable = master
    _chennai_profile(db_session, employee, date(2025, 1, 1), pf_applicable=override, esi_applicable=override)
    flags = _structure(client, employee)["flags"]
    assert flags == {"pf_applicable": expected, "esi_applicable": expected}


@pytest.mark.parametrize("pf", [True, False])
def test_letter_guard_uses_server_resolved_pf_not_client_flags(client, db_session, staff, provisioned, pf):
    from datetime import date
    employee, _, _ = staff
    employee.date_of_joining = date(2025, 1, 1)
    profile = _chennai_profile(db_session, employee, date(2025, 1, 1), pf_applicable=pf, esi_applicable=False)
    body = _body(employee, provisioned)
    body["compensation"].update(
        source="PAYROLL_PROFILE", employer_pf="1800.00", employee_pf="1800.00",
        payroll_reference={"as_of": "2025-01-01", "profile": {"id": profile.id}, "flags": {"pf_applicable": True}})
    response = client.post(BASE, json=body)
    if pf:
        assert response.status_code == 201, response.text
    else:
        assert response.status_code == 422 and "PF is not applicable" in response.text
