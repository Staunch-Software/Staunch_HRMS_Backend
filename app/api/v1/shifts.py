"""HR scheduling. No punch, leave, attendance policy or payroll mutations."""
from calendar import monthrange
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import require_employee_user, require_hr
from app.models.employee import Employee
from app.models.shift import ShiftAssignment, ShiftDefinition
from app.models.user import AdminUser
from app.services import audit

router = APIRouter(prefix="/shifts", tags=["shifts"])
me_router = APIRouter(prefix="/me", tags=["shifts"])


class ShiftInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    start_time: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    end_time: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    color: str = Field(pattern=r"^#[a-fA-F0-9]{6}$")

    @model_validator(mode="after")
    def distinct_times(self):
        if self.start_time == self.end_time:
            raise ValueError("Choose different start and end times.")
        return self


class RosterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: int = Field(gt=0)
    shift_id: int = Field(gt=0)
    work_date: date

    @field_validator("work_date")
    @classmethod
    def valid_day(cls, day):
        if day.year in (1, 9999):
            raise ValueError("Choose a date inside the supported calendar.")
        return day


def _shift(row):
    return dict(id=row.id, name=row.name, start_time=row.start_time.strftime("%H:%M"),
                end_time=row.end_time.strftime("%H:%M"), color=row.color)


def _assignment(row):
    return dict(id=row.id, employee_id=row.employee_id, shift_id=row.shift_id, work_date=row.work_date)


def _commit(db, message):
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, message) from exc


def _get(db, model, key):
    row = db.get(model, key, with_for_update=True)
    if not row:
        raise HTTPException(404, "This record no longer exists. Refresh the roster.")
    return row


def _month_bounds(month):
    year, number = map(int, month.split("-"))
    if not year:
        raise HTTPException(422, "Invalid year.")
    start, end = date(year, number, 1), date(year, number, monthrange(year, number)[1])
    return start, end


@me_router.get("/shifts")
def my_shifts(month: str = Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$"), db: Session = Depends(get_db),
              user: AdminUser = Depends(require_employee_user)):
    start, end = _month_bounds(month)
    rows = db.execute(select(ShiftAssignment.work_date, ShiftDefinition)
                      .join(ShiftDefinition, ShiftDefinition.id == ShiftAssignment.shift_id)
                      .where(ShiftAssignment.employee_id == user.employee_id,
                             ShiftAssignment.work_date.between(start, end))
                      .order_by(ShiftAssignment.work_date))
    return [{"work_date": day, **_shift(shift)} for day, shift in rows]


@router.get("")
def roster(month: str = Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$"),
           span: str = Query(default="month", pattern="^(month|grid|year)$"),
           employee_id: int | None = None, db: Session = Depends(get_db)):
    start, end = _month_bounds(month)
    # Seven extra days cover both week boundaries and an overnight shift
    # ending on the first visible day. Month/list clients keep exact dates.
    if span == "grid":
        start = date.fromordinal(max(date.min.toordinal(), start.toordinal() - 7))
        end = date.fromordinal(min(date.max.toordinal(), end.toordinal() + 7))
    daily = {}
    if span == "year":
        day = ShiftAssignment.work_date
        counts = select(day, func.count()).where(
            day.between(date(start.year, 1, 1), date(start.year, 12, 31)))
        if employee_id is not None:
            counts = counts.where(ShiftAssignment.employee_id == employee_id)
        daily = {d.isoformat(): n for d, n in db.execute(counts.group_by(day))}
    assignments = [] if span == "year" else db.scalars(select(ShiftAssignment).where(
        ShiftAssignment.work_date.between(start, end)
    ).order_by(ShiftAssignment.work_date, ShiftAssignment.id)).all()
    # Show historical assignments for former employees, without exposing full HR records.
    historical = {a.employee_id for a in assignments}
    if span == "year":
        historical = select(ShiftAssignment.employee_id).where(
            ShiftAssignment.work_date.between(date(start.year, 1, 1), date(start.year, 12, 31)))
    employees = db.execute(select(
        Employee.id, Employee.first_name, Employee.middle_name, Employee.last_name,
        Employee.employee_code, Employee.status
    ).where(or_(Employee.status == "Active", Employee.id.in_(historical)))
        .order_by(Employee.first_name, Employee.employee_code))
    return {
        "shifts": [_shift(s) for s in db.scalars(select(ShiftDefinition).order_by(ShiftDefinition.name_key))],
        "employees": [
            dict(id=e.id, name=" ".join(filter(None, (e.first_name, e.middle_name, e.last_name))),
                 code=e.employee_code, active=e.status == "Active") for e in employees
        ],
        "assignments": [_assignment(a) for a in assignments],
        **({"daily": daily} if span == "year" else {}),
    }


def _save(db, actor, shift, values):
    before = _shift(shift) if shift.id else {}
    start, end = time.fromisoformat(values.start_time), time.fromisoformat(values.end_time)
    if shift.id and (shift.start_time, shift.end_time) != (start, end):
        if db.scalar(select(ShiftAssignment.id).where(ShiftAssignment.shift_id == shift.id).limit(1)):
            raise HTTPException(409, "This shift has assignments. Create a new shift to change the hours.")
    shift.name, shift.name_key = values.name, values.name.casefold()
    shift.start_time, shift.end_time, shift.color = start, end, values.color
    db.add(shift)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "A shift with this name already exists.") from exc
    action = "update" if before else "create"
    result = _shift(shift)
    audit.record(db, actor, f"shift.{action}", entity_type="shift", entity_id=shift.id,
                 summary=f"Saved shift {shift.name}", details=audit.changes(before, result))
    db.commit()
    return result


@router.post("", status_code=201)
def create(values: ShiftInput, db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    return _save(db, actor, ShiftDefinition(), values)


@router.put("/{shift_id}")
def update(shift_id: int, values: ShiftInput, db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    return _save(db, actor, _get(db, ShiftDefinition, shift_id), values)


@router.post("/assignments", status_code=201)
def assign(values: RosterInput, db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    # Serialize changes for one employee, including concurrent overnight assignments.
    employee = _get(db, Employee, values.employee_id)
    day = values.work_date
    if (employee.status != "Active" or (employee.date_of_joining and day < employee.date_of_joining)
            or (employee.date_of_leaving and day > employee.date_of_leaving)):
        raise HTTPException(422, "Choose an active employee and a date within their employment.")
    shift = _get(db, ShiftDefinition, values.shift_id)
    nearby = db.execute(select(ShiftAssignment.work_date, ShiftDefinition)
                        .join(ShiftDefinition, ShiftDefinition.id == ShiftAssignment.shift_id)
                        .where(ShiftAssignment.employee_id == employee.id,
                               ShiftAssignment.work_date.between(day - timedelta(days=1), day + timedelta(days=1))))

    def interval(d, s):
        start, end = datetime.combine(d, s.start_time), datetime.combine(d, s.end_time)
        return start, end + timedelta(days=int(end < start))

    start, end = interval(day, shift)
    for other_day, other in nearby:
        other_start, other_end = interval(other_day, other)
        if day == other_day or (start < other_end and other_start < end):
            raise HTTPException(409, f"Conflicts with {other.name} on {other_day}. Remove that assignment first.")
    row = ShiftAssignment(employee_id=employee.id, shift_id=shift.id, work_date=day)
    db.add(row)
    audit.record(db, actor, "shift.assign", entity_type="shift", entity_id=shift.id, employee_id=employee.id,
                 summary=f"Assigned {shift.name} on {day}")
    _commit(db, "Another shift has already been assigned for this day.")
    return _assignment(row)


@router.delete("/assignments/{assignment_id}", status_code=204)
def unassign(assignment_id: int, db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    assignment = _get(db, ShiftAssignment, assignment_id)
    audit.record(db, actor, "shift.unassign", entity_type="shift", entity_id=assignment.shift_id,
                 employee_id=assignment.employee_id, summary=f"Removed assignment for {assignment.work_date}")
    db.delete(assignment)
    db.commit()


@router.delete("/{shift_id}", status_code=204)
def delete(shift_id: int, db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    shift = _get(db, ShiftDefinition, shift_id)
    message = "This shift has assignments. Remove them before deleting it."
    if db.scalar(select(ShiftAssignment.id).where(ShiftAssignment.shift_id == shift_id).limit(1)):
        raise HTTPException(409, message)
    audit.record(db, actor, "shift.delete", entity_type="shift", entity_id=shift.id,
                 summary=f"Deleted shift {shift.name}")
    db.delete(shift)
    _commit(db, message)
