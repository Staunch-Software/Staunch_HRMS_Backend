"""Employees exempt from attendance, payroll or approvals (senior officials).

GET lists every employee with at least one exemption; PUT sets the three
switches of one employee."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.core.db import get_db
from app.core.security import get_current_user
from app.models.employee import Employee
from app.models.user import AdminUser
from app.services import audit
from app.services.reporting import employee_full_name

router = APIRouter(prefix="/employee-exemptions", tags=["employees"], dependencies=[Depends(get_current_user)])

FIELDS = ("attendance_exempt", "payroll_exempt", "approval_exempt")
LABELS = {"attendance_exempt": "attendance", "payroll_exempt": "payroll", "approval_exempt": "approvals"}


class ExemptionsUpdate(BaseModel):
    attendance_exempt: Optional[bool] = None
    payroll_exempt: Optional[bool] = None
    approval_exempt: Optional[bool] = None


class ExemptEmployee(BaseModel):
    id: int
    employee_code: str
    name: str
    department: Optional[str] = None
    designation: Optional[str] = None
    status: str
    attendance_exempt: bool
    payroll_exempt: bool
    approval_exempt: bool


def _row(employee: Employee) -> ExemptEmployee:
    return ExemptEmployee(
        id=employee.id, employee_code=employee.employee_code,
        name=employee_full_name(employee) or employee.employee_code,
        department=employee.department.name if employee.department else None,
        designation=employee.designation.name if employee.designation else None,
        status=employee.status, **{f: bool(getattr(employee, f)) for f in FIELDS},
    )


def _describe(employee: Employee) -> str:
    on = [LABELS[f] for f in FIELDS if getattr(employee, f)]
    return ", ".join(on) if on else "none"


@router.get("", response_model=list[ExemptEmployee])
def list_exempt(db: Session = Depends(get_db)):
    rows = (db.query(Employee)
            .options(joinedload(Employee.department), joinedload(Employee.designation))
            .filter(or_(*(getattr(Employee, f).is_(True) for f in FIELDS)))
            .order_by(Employee.employee_code).all())
    return [_row(e) for e in rows]


@router.put("/{employee_id}", response_model=ExemptEmployee)
def set_exemptions(employee_id: int, payload: ExemptionsUpdate, db: Session = Depends(get_db),
                   user: AdminUser = Depends(get_current_user)):
    employee = db.get(Employee, employee_id)
    if employee is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    before = audit.snapshot(employee, fields=FIELDS)
    for field, value in payload.model_dump(exclude_none=True).items():
        setattr(employee, field, value)
    diff = audit.changes(before, audit.snapshot(employee, fields=FIELDS))
    if diff:
        audit.record(db, user, "employee.exemptions", entity_type="employee", entity_id=employee.id,
                     employee_id=employee.id, details=diff,
                     summary=f"Exemptions of {employee_full_name(employee) or employee.employee_code} "
                             f"({employee.employee_code}) set to: {_describe(employee)}")
    db.commit()
    db.refresh(employee)
    return _row(employee)
