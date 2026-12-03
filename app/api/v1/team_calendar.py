"""Team leave calendar. `me_router`: a manager's team (department members
and direct reports). `router` (HR): everyone, optionally one department.
Either takes ?month=YYYY-MM or ?from=&to= (at most 62 days); HR can also
pass same_department_as=<employee id> (the "also away" check)."""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import require_employee_user
from app.models.employee import Employee
from app.models.user import AdminUser
from app.schemas.team_calendar import TeamCalendar
from app.services.leave import team_calendar

router = APIRouter(tags=["leave"])
me_router = APIRouter(prefix="/me", tags=["self-service"], dependencies=[Depends(require_employee_user)])


def _range(month: Optional[str], date_from: Optional[date], date_to: Optional[date]) -> tuple[date, date]:
    try:
        return team_calendar.resolve_range(month, date_from, date_to, date.today())
    except team_calendar.CalendarRangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@me_router.get("/team-calendar", response_model=TeamCalendar)
def my_team_calendar(
    month: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}$"),
    date_from: Optional[date] = Query(None, alias="from"),
    date_to: Optional[date] = Query(None, alias="to"),
    user: AdminUser = Depends(require_employee_user),
    db: Session = Depends(get_db),
):
    start, end = _range(month, date_from, date_to)
    ids = team_calendar.team_ids(db, user.employee_id)
    if not ids:
        raise HTTPException(status_code=403, detail="The team calendar is for managers with a team.")
    employees = db.query(Employee).filter(Employee.id.in_(ids)).all()
    return team_calendar.build(db, employees, start, end, date.today())


@router.get("/leave/team-calendar", response_model=TeamCalendar)
def hr_team_calendar(
    month: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}$"),
    date_from: Optional[date] = Query(None, alias="from"),
    date_to: Optional[date] = Query(None, alias="to"),
    department_id: Optional[int] = None,
    same_department_as: Optional[int] = None,
    db: Session = Depends(get_db),
):
    start, end = _range(month, date_from, date_to)
    if same_department_as is not None:
        colleague = db.get(Employee, same_department_as)
        if colleague is None:
            raise HTTPException(status_code=404, detail="Employee not found")
        if colleague.department_id is None:
            return team_calendar.build(db, [], start, end, date.today())
        department_id = colleague.department_id
    query = db.query(Employee).filter(Employee.status == "Active")
    if department_id is not None:
        query = query.filter(Employee.department_id == department_id)
    return team_calendar.build(db, query.all(), start, end, date.today())
