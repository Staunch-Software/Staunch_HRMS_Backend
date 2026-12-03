import datetime as dt
from typing import Optional

from pydantic import BaseModel


class CalendarEntry(BaseModel):
    kind: str  # LEAVE | WFH | PERMISSION | HOLIDAY | WEEKLY_OFF
    status: Optional[str] = None  # APPROVED | PENDING (requests only)
    label: str
    name: Optional[str] = None
    half: Optional[str] = None
    detail: Optional[str] = None
    request_id: Optional[int] = None


class CalendarDay(BaseModel):
    date: dt.date
    entries: list[CalendarEntry]


class CalendarPerson(BaseModel):
    employee_id: int
    employee_code: str
    name: str
    department: Optional[str] = None
    days: list[CalendarDay]


class CalendarDate(BaseModel):
    date: dt.date
    weekday: str


class TeamCalendar(BaseModel):
    date_from: dt.date
    date_to: dt.date
    today: Optional[dt.date] = None
    days: list[CalendarDate]
    people: list[CalendarPerson]
