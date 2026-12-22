"""Bank account change - HR: every request company-wide, the dashboard counts,
the proof document and the approve / reject decisions. Approving updates the
employee's existing bank record in the same transaction."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.api.v1.me_bank_change import document_response, run
from app.core.db import get_db
from app.core.security import require_hr
from app.models.bank_change import BC_APPROVED, BC_PENDING_HR, BC_REJECTED, BC_STATUSES, BankChangeRequest
from app.models.employee import Employee
from app.models.user import AdminUser
from app.schemas.bank_change import BankChangeCounts, BankChangeDetail, BankChangeSummary, RemarksBody, RequiredRemarksBody
from app.services import audit
from app.services.bank_change import serialize
from app.services.bank_change import workflow as flow

router = APIRouter(prefix="/hr/bank-change-requests", tags=["bank change (HR)"])


def _get(db: Session, request_id: int, lock: bool = False) -> BankChangeRequest:
    query = db.query(BankChangeRequest).filter(BankChangeRequest.id == request_id)
    r = (query.with_for_update() if lock else query).first()
    if r is None:
        raise HTTPException(status_code=404, detail="Bank change request not found.")
    return r


def _detail(db: Session, r: BankChangeRequest, user: AdminUser) -> BankChangeDetail:
    can_decide = r.status == BC_PENDING_HR and not (user.employee_id is not None and user.employee_id == r.employee_id)
    return serialize.detail(db, r, for_hr=True, can_decide=can_decide)


@router.get("", response_model=list[BankChangeSummary])
def list_requests(status: str = Query("all"), search: Optional[str] = None, db: Session = Depends(get_db)):
    status = status.strip().upper()
    if status != "ALL" and status not in BC_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be ALL or one of {', '.join(BC_STATUSES)}.")
    query = (db.query(BankChangeRequest).join(Employee, Employee.id == BankChangeRequest.employee_id)
             .options(joinedload(BankChangeRequest.employee).joinedload(Employee.department)))
    if status != "ALL":
        query = query.filter(BankChangeRequest.status == status)
    term = (search or "").strip().lower()
    if term:
        like = f"%{term}%"
        query = query.filter(or_(
            func.lower(Employee.employee_code).like(like), func.lower(Employee.first_name).like(like),
            func.lower(func.coalesce(Employee.last_name, "")).like(like),
            func.lower(BankChangeRequest.request_no).like(like),
        ))
    rows = query.order_by(BankChangeRequest.id.desc()).all()
    banks = serialize.current_bank_names(db, sorted({r.employee_id for r in rows}))
    return [serialize.summary(r, for_hr=True, current_bank=banks.get(r.employee_id)) for r in rows]


@router.get("/counts", response_model=BankChangeCounts)
def counts(db: Session = Depends(get_db)):
    by_status = dict(db.query(BankChangeRequest.status, func.count(BankChangeRequest.id))
                     .group_by(BankChangeRequest.status).all())
    return BankChangeCounts(total=sum(by_status.values()), pending=by_status.get(BC_PENDING_HR, 0),
                            approved=by_status.get(BC_APPROVED, 0), rejected=by_status.get(BC_REJECTED, 0))


@router.get("/{request_id}", response_model=BankChangeDetail)
def get_request(request_id: int, user: AdminUser = Depends(require_hr), db: Session = Depends(get_db)):
    return _detail(db, _get(db, request_id), user)


@router.get("/{request_id}/document")
def get_document(request_id: int, user: AdminUser = Depends(require_hr), db: Session = Depends(get_db)):
    r = _get(db, request_id)
    audit.record(db, user, "bank_change.view_document", entity_type="bank_change_request", entity_id=r.id,
                 employee_id=r.employee_id, summary=f"Viewed the proof document of bank change request {r.request_no}")
    db.commit()
    return document_response(r)


@router.post("/{request_id}/approve", response_model=BankChangeDetail)
def approve(request_id: int, payload: Optional[RemarksBody] = None, user: AdminUser = Depends(require_hr),
            db: Session = Depends(get_db)):
    r = _get(db, request_id, lock=True)
    run(db, lambda: flow.approve(db, r, user, payload.remarks if payload else None))
    return _detail(db, r, user)


@router.post("/{request_id}/reject", response_model=BankChangeDetail)
def reject(request_id: int, payload: RequiredRemarksBody, user: AdminUser = Depends(require_hr),
           db: Session = Depends(get_db)):
    r = _get(db, request_id, lock=True)
    run(db, lambda: flow.reject(db, r, user, payload.remarks))
    return _detail(db, r, user)
