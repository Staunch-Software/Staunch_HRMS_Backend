"""One employee per accepted offer, then a separate, explicit payroll handoff."""
import json
import re
from datetime import date

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.employee import Employee, EmployeeBankAccount
from app.models.org import WorkLocation
from app.models.pay_group import PayGroup
from app.models.statutory import EmployeeTaxDeclaration
from app.models.user import AdminUser
from app.services.employee_code import normalize_employee_code
from app.services.leave.balance import credit_year, leave_year_for
from app.services.pay_profiles import PayProfileError, save_profile
from app.services.payroll_engine.pay_group_runner import resolve_pay_profile
from app.services.payroll_engine.statutory.tds import financial_year_for
from .settings import authorize
from .api import Access, Db
from .common import alert, company_config, finish, found, log, now, owned, require
from .models import Opening, RecruitmentDepartment
from .offers import Profile, calculate, latest
from .prejoin import FIELDS, current_files, internal, review_documents, revoke, validate
from .vacancies import stop
from .files import readable

router = APIRouter()


class MappingError(HTTPException):
    def __init__(self, field, source, message, status=409):
        super().__init__(status, message)
        self.issue = dict(field="employee." + field, source=source, message=message)


def phone(value):
    return re.sub(r"[^0-9]", "", value or "")[-10:]


IDENTITY_FIELDS = ("pan_number", "aadhaar_number")


def identity_value(field, value):
    if not value:
        return ""
    text = str(value)
    return "".join(ch for ch in text if ch.isdigit()) if field == "aadhaar_number" else "".join(text.split()).upper()


def check(db, tenant, row, offer, app, person, employee_code=None):
    require(row.status == "VERIFIED" and row.consent_at and row.email_key == person.email_key
            and offer.status == "ACCEPTED" and latest(db, app.id) == offer and app.active
            and app.stage == "PREJOIN", "An accepted offer and verified details are required.")
    job = owned(db, Opening, tenant.id, app.opening_id, True)
    require(job.status == "OPEN" and job.filled_count < job.target_count, "No open position remains.")
    snapshot = json.loads(offer.snapshot)
    org = db.get(RecruitmentDepartment, snapshot["department_id"])
    require(org and org.tenant_id == tenant.id, "Department assignment changed.")
    location = db.get(WorkLocation, snapshot["location_id"])
    require(location and location.status == "Active" and location.id in company_config(db, tenant.id).locations,
            "Work location assignment changed.")
    manager = found(db.get(AdminUser, snapshot["manager_id"]))
    require(manager.is_active, "The hiring manager is inactive.")
    if manager.employee_id:
        department = db.get(RecruitmentDepartment, manager.employee.department_id)
        require(department and department.tenant_id == tenant.id, "Manager is outside the company.")
    values = json.loads(row.draft)
    validate(values, True)
    docs = current_files(db, row)
    require(all(k in docs and readable(docs[k].status) for k in review_documents(row, docs)), "Recheck documents.")
    company = set(db.scalars(select(RecruitmentDepartment.department_id).where(
        RecruitmentDepartment.tenant_id == tenant.id)))
    ids = {field: identity_value(field, values.get(field)) for field in IDENTITY_FIELDS}
    # PAN and Aadhaar belong to one person, so they are checked against every
    # employee (any department or status); contact details within this company.
    for other in db.scalars(select(Employee).execution_options(yield_per=100)):
        matches = {field: ids[field] and ids[field] == identity_value(field, getattr(other, field))
                   for field in IDENTITY_FIELDS}
        if other.department_id in company:
            matches.update(mobile_number=phone(other.mobile_number) == phone(values["mobile_number"]),
                           personal_email=(other.personal_email or "").lower() == person.email)
        for field, matched in matches.items():
            if matched:
                source = "Verified contact" if field == "personal_email" else "Verified personal details"
                raise MappingError(field, source, "Possible existing employee. Resolve the identity match before joining.")
    code = normalize_employee_code(f"REC{row.id}") if employee_code is None else employee_code.strip()
    source = "Generated" if employee_code is None else "HR"
    if not (0 < len(code) <= 30 and code.isprintable()):
        raise MappingError("employee_code", source, "Employee code must have 1 to 30 printable characters.", 422)
    if db.scalar(select(Employee.id).where(Employee.employee_code == code)):
        raise MappingError("employee_code", source, "Employee code already exists.")
    return job, snapshot, manager, values, docs, code


@router.get("/prejoin/{record_id}/preview")
def preview(record_id: int, db: Db, access: Access, employee_code: str | None = None):
    authorize(db, access, "offer")
    context = internal(db, access, record_id)
    tenant, row, offer, app, person = context
    try:
        job, snapshot, manager, values, docs, code = check(db, *context, employee_code)
    except MappingError as error:
        return JSONResponse(status_code=error.status_code,
                            content={"detail": error.detail, "validation_errors": [error.issue]})
    fields, bank, tax = handoff(values, snapshot, manager, person, code, row.planned_date)
    sources = {k: "Verified personal details" if k in values else "Approved offer" for k in fields}
    sources.update(employee_code="HR" if employee_code is not None else "Generated",
                   personal_email="Verified contact", reporting_manager_id="Hiring manager",
                   date_of_joining="Confirmed joining plan")
    mapping = {f"employee.{k}": dict(value=v, source=sources[k]) for k, v in fields.items()}
    for target, items, source in (("bank", bank, "Verified bank details"),
                                  ("tax", tax, "Previous employment"),
                                  ("document", {k: d.id for k,d in docs.items()}, "Verified document")):
        for k, v in items.items():
            mapping[f"{target}.{k}"] = dict(value=v, source=source)
    log(db, tenant.id, access.user, "prejoin", row.id, "JOIN_PREVIEW")
    result = dict(mapping=mapping, version=row.version, employee_code=code, email=person.email, offer=snapshot,
                  values=values, documents=list(docs), planned_date=row.planned_date,
                  remaining=job.target_count - job.filled_count)
    finish(db)
    return result


def handoff(values, snapshot, manager, person, code, day):
    # Preview and write share a single mapping, including any deferred joining date.
    fields = {key: values[key] for section, keys in FIELDS.items()
              if section not in ("Bank", "Previous employment") for key in keys if key in values}
    fields["date_of_birth"] = date.fromisoformat(fields["date_of_birth"])
    fields.update(employee_code=code, personal_email=person.email, date_of_joining=day,
                  department_id=snapshot["department_id"], designation_id=snapshot["designation_id"],
                  reporting_manager_id=manager.employee_id, employment_type=snapshot["employment_type"],
                  work_location_id=snapshot["location_id"])
    bank = {k: values[k] for k in FIELDS["Bank"] if k in values}
    bank["is_primary"] = True
    tax = {k: values[k] for k in ("previous_employer_income", "previous_employer_tds") if k in values}
    if tax:
        tax["financial_year"] = financial_year_for(day)
    return fields, bank, tax


class Joining(BaseModel):
    employee_code: str | None = None
    version: int
    confirmed: bool
    joining_date: date


@router.post("/prejoin/{record_id}/join")
def join(record_id: int, data: Joining, db: Db, access: Access):
    authorize(db, access, "offer")
    context = internal(db, access, record_id)
    tenant, row, offer, app, person = context
    if row.employee_id:
        return dict(employee_id=row.employee_id)
    require(data.confirmed and data.joining_date == row.planned_date and data.joining_date <= now().date(),
            "Confirm actual joining on the planned date. Defer if needed.", 422)
    require(data.version == row.version, "Review the updated details.")
    job, snapshot, manager, values, docs, code = check(db, *context, data.employee_code)
    fields, bank, tax = handoff(values, snapshot, manager, person, code, data.joining_date)
    employee = Employee(**fields, pay_setup_pending=True)
    try:
        db.add(employee)
        db.flush()
        db.add(EmployeeBankAccount(employee_id=employee.id, **bank))
        if tax:
            db.add(EmployeeTaxDeclaration(employee_id=employee.id, **tax))
        for doc in docs.values():
            doc.employee_id = employee.id
        row.employee_id, row.status = employee.id, "JOINED"
        revoke(row)
        app.active, app.stage = False, "JOINED"
        job.filled_count += 1
        if job.filled_count == job.target_count:
            stop(db, job, "FILLED")
        db.flush()
        credit_year(db, leave_year_for(db, data.joining_date), employee_ids=[employee.id],
                    as_of=now().date(), created_by=access.user.id)
        log(db, tenant.id, access.user, "application", app.id, "JOINED", key=f"joined:{row.id}")
        alert(db, tenant.id, "Employee joined. Pay profile pending.", list({manager.id, app.owner_id, tenant.hr_approver_id}))
        result = dict(employee_id=employee.id)
        finish(db)
        return result
    except IntegrityError:
        db.rollback()
        if db.scalar(select(Employee.id).where(Employee.employee_code == code)):
            raise HTTPException(409, "Employee code already exists.") from None
        raise
    except Exception:
        db.rollback()
        raise


class Pay(BaseModel):
    effective_from: date
    pay_group_id: int
    profile: Profile
    reason: str = Field("", max_length=500)


@router.get("/prejoin/{record_id}/pay")
def pay_status(record_id: int, db: Db, access: Access, as_of: date | None = None):
    authorize(db, access, "offer")
    tenant, row, offer, *_ = internal(db, access, record_id)
    require(row.employee_id, "Complete joining first.")
    day = as_of or now().date()
    current = resolve_pay_profile(db, row.employee_id, day)
    return dict(employee_id=row.employee_id, pay_group_id=offer.pay_group_id, offer=json.loads(offer.snapshot),
                effective_from=row.planned_date, as_of=day, current_group=current.pay_group_id if current else None,
                status="Check pay run eligibility" if current else "No effective pay profile")


@router.post("/prejoin/{record_id}/pay-preview")
@router.post("/prejoin/{record_id}/pay")
def pay(record_id: int, data: Pay, db: Db, access: Access, request: Request):
    authorize(db, access, "offer")
    tenant, row, offer, *_ = internal(db, access, record_id)
    require(row.employee_id and data.effective_from >= row.planned_date, "Check the effective date.")
    employee = found(db.scalar(select(Employee).where(Employee.id == row.employee_id).with_for_update()))
    department = db.get(RecruitmentDepartment, employee.department_id)
    require(department and department.tenant_id == tenant.id, "Employee is outside this company.")
    group = found(db.scalar(select(PayGroup).where(PayGroup.id == data.pay_group_id).with_for_update()))
    profile = data.profile.model_dump(mode="json", exclude_none=True)
    original = json.loads(offer.snapshot)
    current = calculate(db, tenant.id, group.id, data.effective_from, profile)
    changed = original["breakup"] != current or group.id != offer.pay_group_id or profile != original["profile"]
    if request.url.path.endswith("pay-preview"):
        return dict(original=original["breakup"], current=current, changed=changed)
    require(not changed or data.reason.strip(), "Document the resolved difference before saving.")
    from app.services.pay_profiles import open_profiles
    require(not open_profiles(db, employee.id) and not resolve_pay_profile(db, employee.id, data.effective_from),
            "An effective profile already exists. Use Pay Profiles for revisions.")
    try:
        save_profile(db, employee, group, data.effective_from, data.profile.model_dump(exclude_none=True), access.user)
    except PayProfileError as exc:
        raise HTTPException(422, str(exc)) from None
    log(db, tenant.id, access.user, "prejoin", row.id, "PAY_PROFILE_CREATED", data.reason)
    return finish(db)
