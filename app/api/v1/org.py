from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import get_current_user
from app.models.employee import Employee
from app.models.org import Department, Designation, WorkLocation
from app.models.user import AdminUser
from app.schemas.org import (
    DepartmentCreate,
    DepartmentRead,
    DepartmentUpdate,
    DesignationCreate,
    DesignationRead,
    DesignationUpdate,
    WorkLocationCreate,
    WorkLocationRead,
    WorkLocationUpdate,
)

from app.services import audit
from app.services.leave import workflow
from app.services.reporting import employee_full_name

router = APIRouter(tags=["org"], dependencies=[Depends(get_current_user)])


# --- Departments -----------------------------------------------------------

def _employee_label(db: Session, employee_id: Optional[int]) -> str:
    employee = db.get(Employee, employee_id) if employee_id else None
    if employee is None:
        return "none"
    return f"{employee_full_name(employee) or employee.employee_code} ({employee.employee_code})"


def _audit_department(db: Session, user: AdminUser, dept: Department, before: dict, created: bool) -> None:
    after = audit.snapshot(dept, exclude=("id", "created_at", "updated_at"))
    diff = audit.changes(before, after)
    if not diff:
        return
    if "manager_employee_id" in diff:
        diff["manager"] = {"from": _employee_label(db, before.get("manager_employee_id")),
                           "to": _employee_label(db, after.get("manager_employee_id"))}
    if created:
        summary = f"Created department {dept.name} ({dept.code})"
    elif "manager" in diff:
        summary = f"Changed manager of {dept.name} from {diff['manager']['from']} to {diff['manager']['to']}"
    else:
        summary = f"Updated department {dept.name}: {', '.join(diff)}"
    audit.record(db, user, "department.create" if created else "department.update", entity_type="department",
                 entity_id=dept.id, summary=summary, details=diff)


def _audit_simple(db: Session, user: AdminUser, kind: str, label: str, obj, before: dict, created: bool) -> None:
    diff = audit.changes(before, audit.snapshot(obj, exclude=("id", "created_at", "updated_at")))
    if not diff:
        return
    name = getattr(obj, "name", None) or obj.id
    summary = f"Created {label} {name}" if created else f"Updated {label} {name}: {', '.join(diff)}"
    audit.record(db, user, f"{kind}.{'create' if created else 'update'}", entity_type=kind, entity_id=obj.id,
                 summary=summary, details=diff)

def _login_employee_ids(db: Session) -> set[int]:
    rows = db.query(AdminUser.employee_id).filter(AdminUser.employee_id.isnot(None), AdminUser.is_active.is_(True))
    return {row[0] for row in rows}


def _department_read(dept: Department, login_ids: set[int]) -> DepartmentRead:
    read = DepartmentRead.model_validate(dept)
    manager = dept.manager
    if manager is not None:
        read.manager_name = employee_full_name(manager) or manager.employee_code
        read.manager_code = manager.employee_code
        read.manager_status = manager.status
        read.manager_has_login = manager.id in login_ids
        if not read.manager_has_login:
            read.warning = f"{read.manager_name} has no login, so approvals will skip them."
    return read


def _saved(db: Session, dept: Department) -> DepartmentRead:
    """Re-routes requests that skipped the manager step now that the
    department may have an eligible manager, then commits."""
    workflow.reroute_pending(db, dept.id)
    db.commit()
    db.refresh(dept)
    return _department_read(dept, _login_employee_ids(db))


def _department_values(db: Session, payload: DepartmentCreate, current: Optional[Department] = None) -> dict:
    values = payload.model_dump()
    if "manager_employee_id" not in payload.model_fields_set:
        values.pop("manager_employee_id")
    manager_id = values.get("manager_employee_id")
    unchanged = current is not None and manager_id == current.manager_employee_id
    if manager_id is not None and not unchanged:
        manager = db.get(Employee, manager_id)
        if manager is None or (manager.status or "").strip().lower() != "active":
            raise HTTPException(status_code=400, detail="The department manager must be an active employee.")
    return values


@router.get("/departments", response_model=list[DepartmentRead])
def list_departments(db: Session = Depends(get_db)):
    login_ids = _login_employee_ids(db)
    return [_department_read(d, login_ids) for d in db.query(Department).order_by(Department.name).all()]


@router.post("/departments", response_model=DepartmentRead, status_code=status.HTTP_201_CREATED)
def create_department(
    payload: DepartmentCreate, db: Session = Depends(get_db), current_user: AdminUser = Depends(get_current_user)
):
    if db.query(Department).filter(Department.code == payload.code).first():
        raise HTTPException(status_code=400, detail=f"Department code '{payload.code}' already exists.")
    dept = Department(**_department_values(db, payload))
    db.add(dept)
    db.flush()
    _audit_department(db, current_user, dept, {}, created=True)
    return _saved(db, dept)


@router.put("/departments/{department_id}", response_model=DepartmentRead)
def update_department(
    department_id: int, payload: DepartmentUpdate, db: Session = Depends(get_db),
    current_user: AdminUser = Depends(get_current_user),
):
    dept = db.get(Department, department_id)
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    if db.query(Department).filter(Department.code == payload.code, Department.id != department_id).first():
        raise HTTPException(status_code=400, detail=f"Department code '{payload.code}' already exists.")
    before = audit.snapshot(dept, exclude=("id", "created_at", "updated_at"))
    for field, value in _department_values(db, payload, dept).items():
        setattr(dept, field, value)
    db.flush()
    _audit_department(db, current_user, dept, before, created=False)
    return _saved(db, dept)


# --- Designations ------------------------------------------------------------

@router.get("/designations", response_model=list[DesignationRead])
def list_designations(db: Session = Depends(get_db)):
    return db.query(Designation).order_by(Designation.name).all()


@router.post("/designations", response_model=DesignationRead, status_code=status.HTTP_201_CREATED)
def create_designation(
    payload: DesignationCreate, db: Session = Depends(get_db), current_user: AdminUser = Depends(get_current_user)
):
    designation = Designation(**payload.model_dump())
    db.add(designation)
    db.flush()
    _audit_simple(db, current_user, "designation", "designation", designation, {}, created=True)
    db.commit()
    db.refresh(designation)
    return designation


@router.put("/designations/{designation_id}", response_model=DesignationRead)
def update_designation(
    designation_id: int, payload: DesignationUpdate, db: Session = Depends(get_db),
    current_user: AdminUser = Depends(get_current_user),
):
    designation = db.get(Designation, designation_id)
    if not designation:
        raise HTTPException(status_code=404, detail="Designation not found")
    before = audit.snapshot(designation, exclude=("id", "created_at", "updated_at"))
    for field, value in payload.model_dump().items():
        setattr(designation, field, value)
    _audit_simple(db, current_user, "designation", "designation", designation, before, created=False)
    db.commit()
    db.refresh(designation)
    return designation


# --- Work Locations ----------------------------------------------------------

@router.get("/work-locations", response_model=list[WorkLocationRead])
def list_work_locations(db: Session = Depends(get_db)):
    return db.query(WorkLocation).order_by(WorkLocation.name).all()


@router.post("/work-locations", response_model=WorkLocationRead, status_code=status.HTTP_201_CREATED)
def create_work_location(
    payload: WorkLocationCreate, db: Session = Depends(get_db), current_user: AdminUser = Depends(get_current_user)
):
    location = WorkLocation(**payload.model_dump())
    db.add(location)
    db.flush()
    _audit_simple(db, current_user, "location", "work location", location, {}, created=True)
    db.commit()
    db.refresh(location)
    return location


@router.put("/work-locations/{location_id}", response_model=WorkLocationRead)
def update_work_location(
    location_id: int, payload: WorkLocationUpdate, db: Session = Depends(get_db),
    current_user: AdminUser = Depends(get_current_user),
):
    location = db.get(WorkLocation, location_id)
    if not location:
        raise HTTPException(status_code=404, detail="Work location not found")
    before = audit.snapshot(location, exclude=("id", "created_at", "updated_at"))
    for field, value in payload.model_dump().items():
        setattr(location, field, value)
    _audit_simple(db, current_user, "location", "work location", location, before, created=False)
    db.commit()
    db.refresh(location)
    return location
