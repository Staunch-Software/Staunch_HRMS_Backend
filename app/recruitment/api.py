from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import get_current_user
from app.models.employee import Employee
from app.models.org import Department, Designation
from app.recruitment.models import HiringRequest, HiringRequestVersion, Opening, OpeningVersion, RecruitmentTenant
from app.models.user import AdminUser
from app.recruitment.schemas import (
    DecisionInput, OpeningCreate, OpeningPage, OpeningRead, RecruitmentChoice, RecruitmentDepartmentRead,
    RecruitmentTenantRead, RequestPage, RequestRead, RequestUpdate, RequestValues, VersionInput, RequestAction,
)
from app.recruitment import service as recruitment
from app.recruitment.service import RecruitmentAccess
from app.services.reporting import employee_full_name

router = APIRouter(prefix="/recruitment", tags=["recruitment"])
Db = Annotated[Session, Depends(get_db)]


def current_user(user: Annotated[AdminUser, Depends(get_current_user)]) -> AdminUser:
    if user.must_change_password:
        raise HTTPException(403, "Password change required")
    return user


User = Annotated[AdminUser, Depends(current_user)]


def company_access(tenant_id: int, db: Db, user: User) -> RecruitmentAccess:
    row = db.execute(recruitment.memberships(db, user).where(
        RecruitmentTenant.id == tenant_id
    )).one_or_none()
    if row is None:
        raise HTTPException(404, "Recruitment company not found.")
    return RecruitmentAccess(row[0], user, row[1])


Access = Annotated[RecruitmentAccess, Depends(company_access)]
company = APIRouter(prefix="/tenants/{tenant_id}")


@router.get("/tenants", response_model=list[RecruitmentTenantRead])
def list_tenants(db: Db, user: User):
    return [
        RecruitmentTenantRead(id=tenant.id, name=tenant.name, role=role)
        for tenant, role in db.execute(recruitment.memberships(db, user).order_by(RecruitmentTenant.name))
    ]


@company.get("/departments", response_model=list[RecruitmentDepartmentRead])
def list_departments(db: Db, access: Access):
    departments = db.scalars(recruitment.department_scope(access).order_by(Department.name)).all()
    designations = db.scalars(
        select(Designation).where(
            Designation.department_id.in_([department.id for department in departments]),
            func.lower(Designation.status) == "active",
        ).order_by(Designation.name)
    ).all()
    grouped = {}
    for designation in designations:
        grouped.setdefault(designation.department_id, []).append(
            RecruitmentChoice(id=designation.id, name=designation.name)
        )
    return [
        RecruitmentDepartmentRead(id=department.id, name=department.name, designations=grouped.get(department.id, []))
        for department in departments
    ]


@company.get("/departments/{department_id}/replacement-employees", response_model=list[RecruitmentChoice])
def list_replacement_employees(
    department_id: int, db: Db, access: Access, q: str = Query(min_length=2, max_length=100),
):
    department = db.scalar(recruitment.department_scope(access).where(Department.id == department_id))
    if department is None:
        raise HTTPException(404, "Department not found.")
    term = q.strip()
    if len(term) < 2:
        return []
    employees = db.scalars(select(Employee).where(
        Employee.department_id == department.id,
        or_(
            Employee.first_name.icontains(term, autoescape=True),
            Employee.last_name.icontains(term, autoescape=True),
            Employee.employee_code.icontains(term, autoescape=True),
        ),
    ).order_by(Employee.first_name, Employee.last_name, Employee.id).limit(30))
    return [
        RecruitmentChoice(id=employee.id, name=f"{employee_full_name(employee)} ({employee.employee_code})")
        for employee in employees
    ]


@company.get("/requests", response_model=RequestPage)
def list_requests(
    db: Db, access: Access,
    status: Literal["DRAFT", "PENDING", "APPROVED", "RETURNED", "REJECTED", "CANCELLED"] | None = None,
    department_id: int | None = Query(None, gt=0),
    q: str | None = Query(None, max_length=120),
    offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50),
):
    queryset = recruitment.visible_requests(access).join(
        HiringRequestVersion,
        (HiringRequestVersion.request_id == HiringRequest.id) & (HiringRequestVersion.revision == HiringRequest.revision),
    )
    if department_id is not None:
        queryset = queryset.where(HiringRequestVersion.department_id == department_id)
    if status is not None:
        queryset = queryset.where(HiringRequest.status == status)
    if q and q.strip():
        term = q.strip()
        filters = [
            HiringRequestVersion.designation_name.icontains(term, autoescape=True),
            HiringRequestVersion.department_name.icontains(term, autoescape=True),
        ]
        code = term.upper().removeprefix("REQ-")
        if code.isascii() and code.isdigit() and len(code) <= 9:
            filters.append(HiringRequest.id == int(code))
        queryset = queryset.where(or_(*filters))
    total = db.scalar(select(func.count()).select_from(queryset.subquery()))
    rows = db.execute(queryset.add_columns(HiringRequestVersion).order_by(
        HiringRequest.id.desc()
    ).offset(offset).limit(limit))
    return RequestPage(
        items=[recruitment.request_read(db, row, snapshot, access) for row, snapshot in rows], total=total,
    )


@company.post("/requests", response_model=RequestRead, status_code=201)
def new_request(payload: RequestValues, db: Db, access: Access):
    return recruitment.save_request(db, access, payload)


@company.get("/requests/{request_id}", response_model=RequestRead)
def read_request(request_id: int, db: Db, access: Access):
    return recruitment.request_status(db, recruitment.find_request(db, access, request_id), access)


@company.put("/requests/{request_id}", response_model=RequestRead)
def update_request(request_id: int, payload: RequestUpdate, db: Db, access: Access):
    return recruitment.save_request(db, access, payload, recruitment.find_request(db, access, request_id, payload.version))


@company.post("/requests/{request_id}/action", response_model=RequestRead)
def change_request(request_id: int, payload: RequestAction, db: Db, access: Access):
    row = recruitment.find_request(db, access, request_id, payload.version)
    return recruitment.change_request(db, access, row, payload)


@company.post("/requests/{request_id}/submit", response_model=RequestRead)
def submit_request(request_id: int, payload: VersionInput, db: Db, access: Access):
    return recruitment.submit_request(db, access, recruitment.find_request(db, access, request_id, payload.version))


@company.post("/requests/{request_id}/decision", response_model=RequestRead)
def decide_request(request_id: int, payload: DecisionInput, db: Db, access: Access):
    return recruitment.decide_request(db, access, recruitment.find_request(db, access, request_id, payload.version), payload)


@company.get("/openings", response_model=OpeningPage)
def list_openings(db: Db, access: Access, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50)):
    access.require_hr()
    queryset = select(Opening, OpeningVersion).join(
        OpeningVersion, (OpeningVersion.opening_id == Opening.id) & (OpeningVersion.version == Opening.current_version),
    ).where(Opening.tenant_id == access.tenant.id)
    total = db.scalar(select(func.count()).select_from(queryset.subquery()))
    rows = db.execute(queryset.order_by(Opening.id.desc()).offset(offset).limit(limit))
    return OpeningPage(items=[recruitment.opening_read(row, version) for row, version in rows], total=total)


@company.get("/openings/{opening_id}", response_model=OpeningRead)
def read_opening(opening_id: int, db: Db, access: Access):
    access.require_hr()
    row = db.scalar(select(Opening).where(Opening.tenant_id == access.tenant.id, Opening.id == opening_id))
    if row is None:
        raise HTTPException(404, "Vacancy not found.")
    return recruitment.opening_read(row, db.get(OpeningVersion, (row.id, row.current_version)))


@company.post("/openings", response_model=OpeningRead, status_code=201)
def new_opening(payload: OpeningCreate, db: Db, access: Access):
    return recruitment.create_opening(db, access, payload)
