"""Settings > Recruitment > Team and approvals: lets the customer's HR switch
Recruitment on and choose its departments, approvers and team from the app,
instead of the server command (app.recruitment.configure). Saving goes
through configure(), so the same rules apply."""
import re
from types import SimpleNamespace
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import tenancy
from app.core.db import get_db
from app.core.security import require_hr
from app.models.employee import Employee
from app.models.org import Department
from app.models.user import ROLE_HR, AdminUser
from app.services import audit
from app.services.payroll_settings import payslip_settings
from app.services.reporting import employee_full_name

from .configure import configure
from .models import RecruitmentDepartment, RecruitmentMember, RecruitmentTenant
from .service import APPROVER, HR, MANAGER

INTERVIEWER = "INTERVIEWER"
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

router = APIRouter(prefix="/recruitment-setup", tags=["recruitment-setup"])


class SetupUser(BaseModel):
    id: int
    name: str
    username: str
    is_hr: bool
    has_employee: bool


class SetupDepartment(BaseModel):
    id: int
    name: str
    other_company: Optional[str] = None


class SetupCompany(BaseModel):
    slug: str
    name: str
    enabled: bool
    departments: list[int]
    hr_approver_id: int
    manager_approver_id: Optional[int] = None
    finance_approver_id: Optional[int] = None
    recruiters: list[int]
    managers: list[int]
    interviewers: list[int]
    careers_url: str
    can_edit: bool
    edit_note: Optional[str] = None


class SetupRead(BaseModel):
    companies: list[SetupCompany]
    departments: list[SetupDepartment]
    users: list[SetupUser]
    suggested_name: str
    suggested_slug: str
    current_user_id: int


class SetupUpdate(BaseModel):
    name: str = Field(min_length=2, max_length=150)
    enabled: bool = True
    departments: list[int] = Field(default_factory=list, max_length=500)
    hr_approver_id: Optional[int] = None
    manager_approver_id: Optional[int] = None
    finance_approver_id: Optional[int] = None
    recruiters: list[int] = Field(default_factory=list, max_length=200)
    managers: list[int] = Field(default_factory=list, max_length=500)
    interviewers: list[int] = Field(default_factory=list, max_length=500)


def _careers_url(slug: str) -> str:
    base = tenancy.candidate_base_url().rstrip("/")
    return f"{base}/careers/{slug}" if base else f"/careers/{slug}"


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:80].strip("-")
    return slug or "careers"


def _users(db: Session) -> dict[int, SetupUser]:
    rows = db.execute(select(AdminUser, Employee).outerjoin(Employee, Employee.id == AdminUser.employee_id)
                      .where(AdminUser.is_active.is_(True)).order_by(AdminUser.username)).all()
    return {
        user.id: SetupUser(id=user.id, name=employee_full_name(employee) or user.username, username=user.username,
                           is_hr=user.role == ROLE_HR, has_employee=user.employee_id is not None)
        for user, employee in rows
    }


def _editor(company: RecruitmentTenant, user: AdminUser, db: Session) -> tuple[bool, Optional[str]]:
    """Once set up, only the company's HR approver changes the team, unless
    that login is no longer active."""
    approver = db.get(AdminUser, company.hr_approver_id)
    if approver is None or not approver.is_active or approver.role != ROLE_HR or approver.id == user.id:
        return True, None
    return False, f"Only the HR approver ({approver.username}) can change the Recruitment team and approvers."


def _read(db: Session, user: AdminUser) -> SetupRead:
    companies = db.scalars(select(RecruitmentTenant).order_by(RecruitmentTenant.name)).all()
    owners = {row.department_id: row.tenant_id for row in db.scalars(select(RecruitmentDepartment))}
    names = {company.id: company.name for company in companies}
    members: dict[int, dict[str, list[int]]] = {}
    for member in db.scalars(select(RecruitmentMember).order_by(RecruitmentMember.user_id)):
        members.setdefault(member.tenant_id, {}).setdefault(member.role, []).append(member.user_id)

    result = []
    for company in companies:
        roles = members.get(company.id, {})
        can_edit, note = _editor(company, user, db)
        result.append(SetupCompany(
            slug=company.slug, name=company.name, enabled=company.enabled,
            departments=sorted(d for d, t in owners.items() if t == company.id),
            hr_approver_id=company.hr_approver_id, manager_approver_id=company.manager_approver_id,
            finance_approver_id=company.finance_approver_id,
            recruiters=[u for u in roles.get(HR, []) if u != company.hr_approver_id],
            managers=roles.get(MANAGER, []), interviewers=roles.get(INTERVIEWER, []),
            careers_url=_careers_url(company.slug), can_edit=can_edit, edit_note=note,
        ))

    departments = [
        SetupDepartment(id=d.id, name=d.name, other_company=None)
        for d in db.scalars(select(Department).where(func.lower(Department.status) == "active")
                            .order_by(Department.name))
    ]
    for department in departments:
        owner = owners.get(department.id)
        if owner is not None:
            department.other_company = names.get(owner)

    tenant = tenancy.current_tenant()
    if tenant is not None and tenancy.is_multi_tenant():
        name = tenant.name
    else:
        name = (getattr(payslip_settings(db), "company_name", None) or "").strip()
    slug = tenant.slug if tenant is not None and tenancy.is_multi_tenant() else _slugify(name)
    return SetupRead(companies=result, departments=departments, users=list(_users(db).values()),
                     suggested_name=name, suggested_slug=slug, current_user_id=user.id)


def _check(payload: SetupUpdate, users: dict[int, SetupUser]) -> None:
    def label(user_id: int) -> str:
        user = users.get(user_id)
        return user.name if user else f"Login {user_id}"

    for user_id in {payload.hr_approver_id, payload.manager_approver_id, payload.finance_approver_id,
                    *payload.recruiters, *payload.managers, *payload.interviewers} - {None}:
        if user_id not in users:
            raise HTTPException(400, f"{label(user_id)} is not an active login. Reload the page and pick again.")
    if payload.hr_approver_id is None:
        raise HTTPException(400, "Choose the HR approver.")
    for user_id in (payload.hr_approver_id, *payload.recruiters):
        if not users[user_id].is_hr:
            raise HTTPException(400, f"{label(user_id)} is not an HR login, so they can't be the HR approver or a "
                                     "recruiter.")
    for user_id in (*payload.managers, *payload.interviewers):
        if not users[user_id].has_employee:
            raise HTTPException(400, f"{label(user_id)} is not linked to an employee, so they can't be a hiring "
                                     "manager or interviewer.")
    steps = [i for i in (payload.manager_approver_id, payload.hr_approver_id, payload.finance_approver_id)
             if i is not None]
    if len(set(steps)) != len(steps):
        raise HTTPException(400, "Each approval step needs a different person.")
    roles: dict[int, str] = {}
    for role, ids in (("HR approver", [payload.hr_approver_id]), ("recruiter", payload.recruiters),
                      ("hiring manager", payload.managers), ("interviewer", payload.interviewers),
                      ("approver", [i for i in (payload.manager_approver_id, payload.finance_approver_id) if i])):
        for user_id in ids:
            if user_id in roles and not (role == "recruiter" and roles[user_id] == "HR approver"):
                raise HTTPException(400, f"{label(user_id)} is picked as both {roles[user_id]} and {role}. "
                                         "Give each person one role.")
            roles.setdefault(user_id, role)


def _friendly(message: str, users: dict[int, SetupUser], db: Session) -> str:
    def user(match):
        found = users.get(int(match.group(1)))
        return found.name if found else match.group(0)

    def department(match):
        row = db.get(Department, int(match.group(1)))
        return f"Department {row.name}" if row else match.group(0)

    message = re.sub(r"(?:User|Member) (\d+)", user, message)
    return re.sub(r"Department (\d+)", department, message)


@router.get("", response_model=SetupRead)
def get_setup(db: Session = Depends(get_db), user: AdminUser = Depends(require_hr)):
    return _read(db, user)


@router.put("/{slug}", response_model=SetupRead)
def save_setup(slug: str, payload: SetupUpdate, db: Session = Depends(get_db),
               user: AdminUser = Depends(require_hr)):
    if not SLUG.fullmatch(slug) or len(slug) > 80:
        raise HTTPException(400, "Use lowercase letters, numbers and single hyphens for the careers address.")
    company = db.scalar(select(RecruitmentTenant).where(RecruitmentTenant.slug == slug))
    if company is not None:
        allowed, note = _editor(company, user, db)
        if not allowed:
            raise HTTPException(403, note)
    users = _users(db)

    if not payload.enabled:
        if company is None:
            raise HTTPException(400, "Recruitment is not set up yet, so there is nothing to switch off.")
        args = SimpleNamespace(slug=slug, disable=True)
    else:
        _check(payload, users)
        kept = set()
        if company is not None:
            kept = set(db.scalars(select(RecruitmentDepartment.department_id)
                                  .where(RecruitmentDepartment.tenant_id == company.id)))
        departments = sorted(kept | set(payload.departments))
        if not departments:
            raise HTTPException(400, "Choose at least one department that hires through Recruitment.")
        args = SimpleNamespace(
            slug=slug, disable=False, name=payload.name.strip(), department=departments,
            hr_approver=payload.hr_approver_id, manager_approver=payload.manager_approver_id,
            finance_approver=payload.finance_approver_id, recruiter=list(payload.recruiters),
            manager=list(payload.managers), interviewer=list(payload.interviewers),
        )
    created = company is None
    try:
        saved = configure(db, args)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, _friendly(str(exc), users, db)) from None
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Someone else changed Recruitment at the same time. Reload and try again.") from None

    if not payload.enabled:
        summary = f"Switched Recruitment off for {saved.name}"
    elif created:
        summary = f"Set up Recruitment for {saved.name} (careers address {slug})"
    else:
        summary = f"Changed the Recruitment team and approvers of {saved.name}"
    audit.record(db, user, "recruitment.setup", entity_type="RecruitmentTenant", entity_id=saved.id,
                 summary=summary, details={
                     "enabled": saved.enabled, "departments": len(getattr(args, "department", []) or []),
                     "hr_approver_id": saved.hr_approver_id, "manager_approver_id": saved.manager_approver_id,
                     "finance_approver_id": saved.finance_approver_id,
                 })
    db.commit()
    return _read(db, user)
