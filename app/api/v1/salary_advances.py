"""Salary advances (HR) and the employee's own advances (portal, read-only)."""
from datetime import date
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import get_current_user, require_employee_user
from app.models.employee import Employee
from app.models.salary_advance import (
    ADVANCE_ACTIVE,
    ADVANCE_CANCELLED,
    ADVANCE_CLOSED,
    ADVANCE_STATUSES,
    RECOVERY_FINAL,
    AdvanceRecovery,
    SalaryAdvance,
)
from app.models.user import AdminUser
from app.services import advances as svc
from app.services import audit

router = APIRouter(prefix="/salary-advances", tags=["salary-advances"], dependencies=[Depends(get_current_user)])
me_router = APIRouter(prefix="/me", tags=["self-service"], dependencies=[Depends(require_employee_user)])


class AdvanceCreate(BaseModel):
    employee_id: int
    amount: Decimal = Field(gt=0)
    given_on: date
    reason: Optional[str] = None
    recovery_start: str
    installment_amount: Optional[Decimal] = Field(default=None, gt=0)
    installments: Optional[int] = Field(default=None, gt=0, le=120)
    notes: Optional[str] = None


class AdvanceUpdate(BaseModel):
    amount: Optional[Decimal] = Field(default=None, gt=0)
    given_on: Optional[date] = None
    reason: Optional[str] = None
    recovery_start: Optional[str] = None
    installment_amount: Optional[Decimal] = Field(default=None, gt=0)
    installments: Optional[int] = Field(default=None, gt=0, le=120)
    notes: Optional[str] = None


class SkipMonth(BaseModel):
    month: str
    skip: bool = True


class NoteBody(BaseModel):
    note: Optional[str] = None


def _get(db: Session, advance_id: int) -> SalaryAdvance:
    advance = db.get(SalaryAdvance, advance_id)
    if advance is None:
        raise HTTPException(status_code=404, detail="Salary advance not found")
    return advance


def _check_month(value: Optional[str], what: str = "recovery_start") -> None:
    if not svc.valid_month(value):
        raise HTTPException(status_code=400, detail=f"{what} must be a month as YYYY-MM, e.g. 2026-12.")


def _require_active(advance: SalaryAdvance) -> None:
    if advance.status != ADVANCE_ACTIVE:
        raise HTTPException(status_code=400, detail=f"The advance is {advance.status.lower()}.")


def _money(value) -> str:
    return f"Rs. {svc.d(value):,.2f}"


@router.get("")
def list_advances(status: Optional[str] = None, employee_id: Optional[int] = None, db: Session = Depends(get_db)):
    query = db.query(SalaryAdvance)
    if status:
        if status not in ADVANCE_STATUSES:
            raise HTTPException(status_code=400, detail=f"status must be one of {', '.join(ADVANCE_STATUSES)}")
        query = query.filter(SalaryAdvance.status == status)
    if employee_id is not None:
        query = query.filter(SalaryAdvance.employee_id == employee_id)
    rows = query.order_by(SalaryAdvance.given_on.desc(), SalaryAdvance.id.desc()).all()
    return [svc.advance_dict(a) for a in rows]


@router.post("", status_code=201)
def create_advance(payload: AdvanceCreate, db: Session = Depends(get_db),
                   user: AdminUser = Depends(get_current_user)):
    employee = db.get(Employee, payload.employee_id)
    if employee is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    if employee.payroll_exempt:
        raise HTTPException(status_code=400, detail=f"{employee.employee_code} is exempt from payroll, so an advance "
                                                    "cannot be recovered from salary.")
    _check_month(payload.recovery_start)
    if (payload.installment_amount is None) == (payload.installments is None):
        raise HTTPException(status_code=400,
                            detail="Give either a monthly installment amount or a number of installments.")
    installment = (svc.installment_for(payload.amount, payload.installments) if payload.installments
                   else payload.installment_amount)
    if installment > payload.amount:
        raise HTTPException(status_code=400, detail="The installment cannot be more than the advance.")
    advance = SalaryAdvance(
        employee_id=employee.id, amount=payload.amount, given_on=payload.given_on, reason=payload.reason,
        recovery_start=payload.recovery_start, installment_amount=installment, installments=payload.installments,
        status=ADVANCE_ACTIVE, skip_months=[], notes=payload.notes, created_by=user.username,
    )
    db.add(advance)
    db.flush()
    audit.record(db, user, "salary_advance.create", entity_type="salary_advance", entity_id=advance.id,
                 employee_id=employee.id,
                 summary=f"Salary advance {_money(advance.amount)} to {employee.employee_code}, "
                         f"{_money(installment)}/month from {advance.recovery_start}",
                 details={"amount": float(advance.amount), "installment_amount": float(installment),
                          "recovery_start": advance.recovery_start})
    db.commit()
    db.refresh(advance)
    return svc.advance_dict(advance, detail=True)


@router.get("/{advance_id}")
def get_advance(advance_id: int, db: Session = Depends(get_db)):
    return svc.advance_dict(_get(db, advance_id), detail=True)


@router.put("/{advance_id}")
def update_advance(advance_id: int, payload: AdvanceUpdate, db: Session = Depends(get_db),
                   user: AdminUser = Depends(get_current_user)):
    advance = _get(db, advance_id)
    _require_active(advance)
    values = payload.model_dump(exclude_unset=True)
    tracked = ("amount", "given_on", "reason", "recovery_start", "installment_amount", "installments", "notes")
    before = {k: getattr(advance, k) for k in tracked}
    if advance.recoveries and any(values.get(k) is not None and values[k] != before[k]
                                  for k in ("amount", "given_on")):
        raise HTTPException(status_code=400,
                            detail="The amount and date cannot change once something has been recovered.")
    if values.get("recovery_start") is not None:
        _check_month(values["recovery_start"])
    for key in ("amount", "given_on", "reason", "recovery_start", "notes"):
        if key in values and (values[key] is not None or key in ("reason", "notes")):
            setattr(advance, key, values[key])
    if values.get("installments") is not None:
        advance.installments = values["installments"]
        advance.installment_amount = svc.installment_for(advance.amount, values["installments"])
    elif values.get("installment_amount") is not None:
        advance.installment_amount = values["installment_amount"]
        advance.installments = None
    elif "amount" in values and advance.installments:
        advance.installment_amount = svc.installment_for(advance.amount, advance.installments)
    if svc.d(advance.installment_amount) > svc.d(advance.amount):
        raise HTTPException(status_code=400, detail="The installment cannot be more than the advance.")
    diff = audit.changes(before, {k: getattr(advance, k) for k in tracked})
    if diff:
        audit.record(db, user, "salary_advance.update", entity_type="salary_advance", entity_id=advance.id,
                     employee_id=advance.employee_id,
                     summary=f"Edited salary advance #{advance.id} ({', '.join(diff)})", details=diff)
    db.commit()
    db.refresh(advance)
    return svc.advance_dict(advance, detail=True)


@router.post("/{advance_id}/skip-month")
def skip_month(advance_id: int, payload: SkipMonth, db: Session = Depends(get_db),
               user: AdminUser = Depends(get_current_user)):
    advance = _get(db, advance_id)
    _require_active(advance)
    _check_month(payload.month, "month")
    skips = set(advance.skip_months or [])
    if payload.skip:
        if any(r.month == payload.month for r in advance.recoveries):
            raise HTTPException(status_code=400, detail=f"{payload.month} already has a recovery.")
        skips.add(payload.month)
    else:
        skips.discard(payload.month)
    advance.skip_months = sorted(skips)
    verb = "Skipped" if payload.skip else "Restored"
    audit.record(db, user, "salary_advance.update", entity_type="salary_advance", entity_id=advance.id,
                 employee_id=advance.employee_id,
                 summary=f"{verb} recovery of salary advance #{advance.id} for {payload.month}",
                 details={"month": payload.month, "skip": payload.skip})
    db.commit()
    db.refresh(advance)
    return svc.advance_dict(advance, detail=True)


@router.post("/{advance_id}/close")
def close_advance(advance_id: int, payload: NoteBody, db: Session = Depends(get_db),
                  user: AdminUser = Depends(get_current_user)):
    """The outstanding amount was repaid outside payroll: records it and closes."""
    advance = _get(db, advance_id)
    _require_active(advance)
    left = svc.outstanding(advance)
    today = date.today()
    if left > 0:
        recovery = AdvanceRecovery(amount=left, month=svc.month_of(today), status=RECOVERY_FINAL,
                                   note=payload.note or "Repaid outside payroll")
        advance.recoveries.append(recovery)
        db.add(recovery)
    advance.status = ADVANCE_CLOSED
    advance.closed_on = today
    advance.closed_by = user.username
    advance.close_note = payload.note
    audit.record(db, user, "salary_advance.close", entity_type="salary_advance", entity_id=advance.id,
                 employee_id=advance.employee_id,
                 summary=f"Closed salary advance #{advance.id}; {_money(left)} recorded as repaid",
                 details={"repaid_outside_payroll": float(left), "note": payload.note})
    db.commit()
    db.refresh(advance)
    return svc.advance_dict(advance, detail=True)


@router.post("/{advance_id}/cancel")
def cancel_advance(advance_id: int, payload: NoteBody, db: Session = Depends(get_db),
                   user: AdminUser = Depends(get_current_user)):
    advance = _get(db, advance_id)
    _require_active(advance)
    if advance.recoveries:
        raise HTTPException(status_code=400,
                            detail="Part of this advance has been recovered; close it instead of cancelling.")
    advance.status = ADVANCE_CANCELLED
    advance.closed_on = date.today()
    advance.closed_by = user.username
    advance.close_note = payload.note
    audit.record(db, user, "salary_advance.cancel", entity_type="salary_advance", entity_id=advance.id,
                 employee_id=advance.employee_id,
                 summary=f"Cancelled salary advance #{advance.id} ({_money(advance.amount)})",
                 details={"note": payload.note})
    db.commit()
    db.refresh(advance)
    return svc.advance_dict(advance, detail=True)


@me_router.get("/salary-advances")
def my_advances(db: Session = Depends(get_db), user: AdminUser = Depends(require_employee_user)):
    rows = (
        db.query(SalaryAdvance)
        .filter(SalaryAdvance.employee_id == user.employee_id, SalaryAdvance.status != ADVANCE_CANCELLED)
        .order_by(SalaryAdvance.given_on.desc(), SalaryAdvance.id.desc())
        .all()
    )
    keys = ("id", "amount", "given_on", "reason", "recovery_start", "installment_amount", "status", "recovered",
            "outstanding", "next_recovery_month")
    out = []
    for advance in rows:
        full = svc.advance_dict(advance)
        out.append({**{k: full[k] for k in keys},
                    "recoveries": [{"month": r.month, "amount": float(svc.d(r.amount)), "status": r.status}
                                   for r in advance.recoveries]})
    return out
