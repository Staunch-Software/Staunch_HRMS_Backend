"""Full and final settlements (HR only): preview, draft, manual lines,
submit / approve (maker-checker as for payroll runs) / mark paid / cancel,
statement PDF and Excel, and the settlement settings."""
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import get_current_user
from app.models.employee import Employee
from app.models.final_settlement import (
    ENCASHMENT_BASES,
    FS_APPROVED,
    FS_CANCELLED,
    FS_DRAFT,
    FS_PAID,
    FS_PENDING_APPROVAL,
    FS_STATUSES,
    FinalSettlement,
)
from app.models.user import AdminUser
from app.models.resignation import RS_HR_APPROVED, ResignationRequest
from app.services import audit
from app.services.approval_settings import maker_checker_enabled
from app.services.resignation import workflow as resignation_flow
from app.services.final_settlement import calculate as calc
from app.services.final_settlement import statement
from app.services.payslip.render import PayslipRenderError

router = APIRouter(tags=["final-settlements"], dependencies=[Depends(get_current_user)])

OPEN = (FS_DRAFT, FS_PENDING_APPROVAL, FS_APPROVED, FS_PAID)


class SettlementInputBody(BaseModel):
    resignation_date: Optional[date] = None
    last_working_day: date
    notice_period_days: Optional[int] = Field(default=None, ge=0, le=365)
    notice_recovery_waived: bool = False
    waiver_reason: Optional[str] = None
    lop_days: Optional[Decimal] = Field(default=None, ge=0)
    monthly_basic_da_override: Optional[Decimal] = Field(default=None, ge=0)
    monthly_gross_override: Optional[Decimal] = Field(default=None, ge=0)
    remarks: Optional[str] = None


class SettlementCreate(SettlementInputBody):
    employee_id: int


class ManualLineBody(BaseModel):
    label: str
    type: str
    amount: Decimal
    notes: Optional[str] = None


class MarkPaidBody(BaseModel):
    paid_on: date
    payment_reference: Optional[str] = None


class CancelBody(BaseModel):
    reason: Optional[str] = None


class SettingsBody(BaseModel):
    encashable_leave_codes: Optional[list[str]] = None
    encashment_basis: Optional[str] = None
    basic_da_codes: Optional[list[str]] = None
    default_notice_days: Optional[int] = Field(default=None, ge=0, le=365)
    gratuity_cap: Optional[Decimal] = Field(default=None, ge=0)


def _employee(db: Session, employee_id: int) -> Employee:
    employee = db.get(Employee, employee_id)
    if employee is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    return employee


def _get(db: Session, settlement_id: int) -> FinalSettlement:
    s = db.get(FinalSettlement, settlement_id)
    if s is None:
        raise HTTPException(status_code=404, detail="Final settlement not found")
    return s


def _inputs(employee_id: int, body: SettlementInputBody) -> calc.Inputs:
    return calc.Inputs(employee_id=employee_id, **body.model_dump())


def _calculate(db: Session, employee: Employee, inp: calc.Inputs, manual=None) -> dict:
    try:
        return calc.calculate(db, employee, inp, manual)
    except calc.SettlementError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None


def _require(s: FinalSettlement, *statuses: str, action: str) -> None:
    if s.status not in statuses:
        raise HTTPException(status_code=400,
                            detail=f"Cannot {action} a settlement in status {s.status.replace('_', ' ').lower()}.")


def _label(s: FinalSettlement) -> str:
    e = s.employee
    return f"final settlement #{s.id} for {e.employee_code if e else s.employee_id}"


def _open_for(db: Session, employee_id: int, exclude: Optional[int] = None) -> Optional[FinalSettlement]:
    query = db.query(FinalSettlement).filter(FinalSettlement.employee_id == employee_id,
                                             FinalSettlement.status.in_(OPEN))
    if exclude is not None:
        query = query.filter(FinalSettlement.id != exclude)
    return query.order_by(FinalSettlement.id.desc()).first()


def _set_inputs(s: FinalSettlement, body: SettlementInputBody) -> None:
    for key, value in body.model_dump().items():
        setattr(s, key, value)


def _done(db: Session, s: FinalSettlement) -> dict:
    db.commit()
    db.refresh(s)
    return statement.to_dict(db, s)


# --- settings -----------------------------------------------------------------

@router.get("/final-settlement-settings")
def get_settings(db: Session = Depends(get_db)):
    return calc.settings_dict(db)


@router.put("/final-settlement-settings")
def put_settings(payload: SettingsBody, db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user)):
    values = payload.model_dump(exclude_unset=True)
    if values.get("encashment_basis") is not None and values["encashment_basis"] not in ENCASHMENT_BASES:
        raise HTTPException(status_code=400, detail=f"encashment_basis must be one of {', '.join(ENCASHMENT_BASES)}")
    before = calc.settings_dict(db)
    try:
        calc.update_settings(db, values, user.id)
    except calc.SettlementError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    after = calc.settings_dict(db)
    keys = ("encashable_leave_codes", "encashment_basis", "basic_da_codes", "default_notice_days", "gratuity_cap")
    diff = audit.changes({k: before[k] for k in keys}, {k: after[k] for k in keys})
    if diff:
        audit.record(db, user, "final_settlement.settings", entity_type="final_settlement_settings",
                     summary=f"Changed final settlement settings ({', '.join(diff)})", details=diff)
    db.commit()
    return calc.settings_dict(db)


# --- settlements --------------------------------------------------------------

@router.get("/final-settlements")
def list_settlements(status: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(FinalSettlement)
    if status:
        if status not in FS_STATUSES:
            raise HTTPException(status_code=400, detail=f"status must be one of {', '.join(FS_STATUSES)}")
        query = query.filter(FinalSettlement.status == status)
    rows = []
    for s in query.order_by(FinalSettlement.id.desc()).all():
        e = s.employee
        rows.append({
            "id": s.id, "employee_id": s.employee_id, "employee_code": e.employee_code if e else None,
            "employee_name": calc.employee_name(e), "department": e.department.name if e and e.department else None,
            "last_working_day": s.last_working_day, "net_payable": float(s.net_payable or 0), "status": s.status,
            "created_at": s.created_at, "approved_by": s.approved_by, "paid_on": s.paid_on,
        })
    return rows


@router.get("/final-settlements/employee-defaults/{employee_id}")
def employee_defaults(employee_id: int, db: Session = Depends(get_db)):
    employee = _employee(db, employee_id)
    profile, group = calc._resolve_profile(db, employee.id, employee.date_of_leaving or date.today())
    existing = _open_for(db, employee.id)
    resignation = db.query(ResignationRequest).filter(
        ResignationRequest.employee_id == employee.id, ResignationRequest.status == RS_HR_APPROVED
    ).order_by(ResignationRequest.id.desc()).first()
    return {
        "employee_id": employee.id, "employee_code": employee.employee_code,
        "employee_name": calc.employee_name(employee), "date_of_joining": employee.date_of_joining,
        "notice_start_date": employee.notice_start_date, "date_of_leaving": employee.date_of_leaving,
        "status": employee.status, "pay_group_code": group.code if group else None,
        "default_notice_days": calc.get_settings(db).default_notice_days,
        "open_settlement_id": existing.id if existing else None,
        # The HR-approved resignation of this employee, to pre-fill the settlement inputs.
        "resignation": {
            "id": resignation.id, "request_no": resignation.request_no,
            "resignation_date": resignation.resignation_date,
            "last_working_day": resignation.confirmed_last_working_day,
            "notice_period_days": resignation.notice_period_days,
        } if resignation else None,
    }


@router.post("/final-settlements/preview")
def preview(payload: SettlementCreate, db: Session = Depends(get_db)):
    employee = _employee(db, payload.employee_id)
    inp = _inputs(employee.id, SettlementInputBody(**payload.model_dump(exclude={"employee_id"})))
    result = _calculate(db, employee, inp)
    out = statement.preview_dict(db, employee, inp, result)
    db.rollback()
    return out


@router.post("/final-settlements", status_code=201)
def create(payload: SettlementCreate, db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user)):
    employee = _employee(db, payload.employee_id)
    existing = _open_for(db, employee.id)
    if existing is not None:
        raise HTTPException(status_code=409,
                            detail=f"{employee.employee_code} already has final settlement #{existing.id} "
                                   f"({existing.status.replace('_', ' ').lower()}).")
    body = SettlementInputBody(**payload.model_dump(exclude={"employee_id"}))
    result = _calculate(db, employee, _inputs(employee.id, body))
    s = FinalSettlement(employee_id=employee.id, status=FS_DRAFT, created_by=user.username)
    _set_inputs(s, body)
    s.employee = employee
    calc.apply_result(s, result, user)
    db.add(s)
    db.flush()
    audit.record(db, user, "final_settlement.create", entity_type="final_settlement", entity_id=s.id,
                 employee_id=employee.id,
                 summary=f"Created {_label(s)} (LWD {s.last_working_day:%d %b %Y}, net {calc.rs(s.net_payable)})")
    return _done(db, s)


@router.get("/final-settlements/{settlement_id}")
def get_settlement(settlement_id: int, db: Session = Depends(get_db)):
    return statement.to_dict(db, _get(db, settlement_id))


def _recalc(db: Session, s: FinalSettlement, user: AdminUser) -> None:
    try:
        calc.recalculate(db, s, user)
    except calc.SettlementError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    s.status = FS_DRAFT
    s.submitted_by = None
    s.submitted_at = None


@router.put("/final-settlements/{settlement_id}")
def update(settlement_id: int, payload: SettlementInputBody, db: Session = Depends(get_db),
           user: AdminUser = Depends(get_current_user)):
    s = _get(db, settlement_id)
    _require(s, FS_DRAFT, FS_PENDING_APPROVAL, action="edit")
    _set_inputs(s, payload)
    _recalc(db, s, user)
    audit.record(db, user, "final_settlement.recalculate", entity_type="final_settlement", entity_id=s.id,
                 employee_id=s.employee_id, summary=f"Edited and recalculated {_label(s)} "
                                                    f"(net {calc.rs(s.net_payable)})")
    return _done(db, s)


@router.post("/final-settlements/{settlement_id}/recalculate")
def recalculate(settlement_id: int, db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user)):
    s = _get(db, settlement_id)
    _require(s, FS_DRAFT, FS_PENDING_APPROVAL, action="recalculate")
    _recalc(db, s, user)
    audit.record(db, user, "final_settlement.recalculate", entity_type="final_settlement", entity_id=s.id,
                 employee_id=s.employee_id, summary=f"Recalculated {_label(s)} (net {calc.rs(s.net_payable)})")
    return _done(db, s)


def _retotal(s: FinalSettlement, lines: list) -> None:
    s.lines = lines
    totals = calc.totals_of(lines)
    s.total_earnings, s.total_deductions, s.net_payable = (
        totals["total_earnings"], totals["total_deductions"], totals["net_payable"])


@router.post("/final-settlements/{settlement_id}/manual-lines")
def add_manual_line(settlement_id: int, payload: ManualLineBody, db: Session = Depends(get_db),
                    user: AdminUser = Depends(get_current_user)):
    s = _get(db, settlement_id)
    _require(s, FS_DRAFT, action="change")
    try:
        line = calc.manual_line(payload.label, payload.type, payload.amount, payload.notes)
    except calc.SettlementError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    _retotal(s, [*(s.lines or []), line])
    audit.record(db, user, "final_settlement.recalculate", entity_type="final_settlement", entity_id=s.id,
                 employee_id=s.employee_id,
                 summary=f"Added {payload.type.lower()} '{line['label']}' {calc.rs(line['amount'])} to {_label(s)}")
    return _done(db, s)


@router.delete("/final-settlements/{settlement_id}/manual-lines/{line_id}")
def remove_manual_line(settlement_id: int, line_id: str, db: Session = Depends(get_db),
                       user: AdminUser = Depends(get_current_user)):
    s = _get(db, settlement_id)
    _require(s, FS_DRAFT, action="change")
    line = next((ln for ln in s.lines or [] if ln.get("manual") and ln.get("id") == line_id), None)
    if line is None:
        raise HTTPException(status_code=404, detail="Manual line not found")
    _retotal(s, [ln for ln in s.lines if ln is not line])
    audit.record(db, user, "final_settlement.recalculate", entity_type="final_settlement", entity_id=s.id,
                 employee_id=s.employee_id, summary=f"Removed '{line['label']}' from {_label(s)}")
    return _done(db, s)


@router.post("/final-settlements/{settlement_id}/submit")
def submit(settlement_id: int, db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user)):
    s = _get(db, settlement_id)
    _require(s, FS_DRAFT, action="submit")
    s.status = FS_PENDING_APPROVAL
    s.submitted_by = user.username
    s.submitted_at = datetime.now(timezone.utc)
    audit.record(db, user, "final_settlement.submit", entity_type="final_settlement", entity_id=s.id,
                 employee_id=s.employee_id, summary=f"Submitted {_label(s)} for approval")
    return _done(db, s)


@router.post("/final-settlements/{settlement_id}/approve")
def approve(settlement_id: int, db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user)):
    s = _get(db, settlement_id)
    if maker_checker_enabled(db):
        if s.status != FS_PENDING_APPROVAL:
            raise HTTPException(status_code=400,
                                detail="Maker-checker is on: submit the settlement for approval first.")
        if user.username in (s.calculated_by, s.submitted_by):
            raise HTTPException(status_code=403, detail="Maker-checker is on: a different HR user must approve "
                                                        "a settlement you prepared or submitted.")
    else:
        _require(s, FS_DRAFT, FS_PENDING_APPROVAL, action="approve")
    pending_exit = resignation_flow.exit_pending_for_settlement(db, s.employee_id)
    if pending_exit is not None:
        raise HTTPException(status_code=409,
                            detail=f"Publish the relieving and experience letters of resignation "
                                   f"{pending_exit.request_no} first: approving the settlement deactivates the "
                                   "employee's login, which they need to download their letters.")
    try:
        effects = calc.apply_approval(db, s, user)
    except calc.SettlementError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    s.status = FS_APPROVED
    s.approved_by = user.username
    s.approved_at = datetime.now(timezone.utc)
    audit.record(db, user, "final_settlement.approve", entity_type="final_settlement", entity_id=s.id,
                 employee_id=s.employee_id,
                 summary=f"Approved {_label(s)} (net {calc.rs(s.net_payable)}); employee marked "
                         f"{calc.LEAVER_STATUS} from {s.last_working_day:%d %b %Y}"
                         + ("; login disabled" if effects["login_disabled"] else ""),
                 details=effects)
    return _done(db, s)


@router.post("/final-settlements/{settlement_id}/mark-paid")
def mark_paid(settlement_id: int, payload: MarkPaidBody, db: Session = Depends(get_db),
              user: AdminUser = Depends(get_current_user)):
    s = _get(db, settlement_id)
    _require(s, FS_APPROVED, action="mark as paid")
    s.status = FS_PAID
    s.paid_on = payload.paid_on
    s.payment_reference = (payload.payment_reference or "").strip() or None
    audit.record(db, user, "final_settlement.pay", entity_type="final_settlement", entity_id=s.id,
                 employee_id=s.employee_id,
                 summary=f"Marked {_label(s)} paid on {s.paid_on:%d %b %Y}"
                         + (f" (ref {s.payment_reference})" if s.payment_reference else ""),
                 details={"paid_on": s.paid_on.isoformat(), "payment_reference": s.payment_reference})
    return _done(db, s)


@router.post("/final-settlements/{settlement_id}/cancel")
def cancel(settlement_id: int, payload: CancelBody, db: Session = Depends(get_db),
           user: AdminUser = Depends(get_current_user)):
    s = _get(db, settlement_id)
    _require(s, FS_DRAFT, FS_PENDING_APPROVAL, action="cancel")
    s.status = FS_CANCELLED
    s.cancelled_by = user.username
    s.cancelled_at = datetime.now(timezone.utc)
    s.cancel_reason = payload.reason
    audit.record(db, user, "final_settlement.cancel", entity_type="final_settlement", entity_id=s.id,
                 employee_id=s.employee_id, summary=f"Cancelled {_label(s)}",
                 details={"reason": payload.reason} if payload.reason else None)
    return _done(db, s)


@router.get("/final-settlements/{settlement_id}/statement.pdf")
def statement_pdf(settlement_id: int, db: Session = Depends(get_db)):
    s = _get(db, settlement_id)
    try:
        pdf = statement.render_pdf(db, s)
    except PayslipRenderError:
        raise HTTPException(status_code=500, detail="The settlement statement PDF could not be generated.") from None
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{statement.filename(s, "pdf")}"'})


@router.get("/final-settlements/{settlement_id}/statement.xlsx")
def statement_xlsx(settlement_id: int, db: Session = Depends(get_db)):
    s = _get(db, settlement_id)
    return Response(
        content=statement.render_xlsx(db, s),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{statement.filename(s, "xlsx")}"'},
    )
