"""Work schedules belong to the customer database, alongside employees."""
from datetime import date, time

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, String, Time, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class ShiftDefinition(Base, TimestampMixin):
    __tablename__ = "shift_definitions"
    __table_args__ = (CheckConstraint("start_time <> end_time", name="ck_shift_times"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    name_key: Mapped[str] = mapped_column(String(240), unique=True)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    color: Mapped[str] = mapped_column(String(7))


class ShiftAssignment(Base, TimestampMixin):
    __tablename__ = "shift_assignments"
    __table_args__ = (
        UniqueConstraint("employee_id", "work_date", name="uq_shift_employee_date"),
        Index("ix_shift_work_date", "work_date"),
        Index("ix_shift_definition", "shift_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    shift_id: Mapped[int] = mapped_column(ForeignKey("shift_definitions.id", ondelete="RESTRICT"))
    work_date: Mapped[date] = mapped_column(Date)
