"""HR review of sign-in access requests (Email OTP and unlinked Microsoft
accounts). Only HR logins may view or decide them."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import client_ip, require_hr
from app.models.access_request import ACCESS_STATUSES, AUTH_METHODS, STATUS_APPROVED, STATUS_PENDING, AccessRequest
from app.models.employee import Employee
from app.models.user import AdminUser
from app.models.audit import AuditLog
from app.schemas.access_request import (
    AccessHistoryEntry,
    AccessRequestDetail,
    AccessRequestList,
    AccessRequestRow,
    EmployeeOption,
    ApproveRequest,
    DecisionRequest,
)
from app.services import access_requests as service
from app.services.reporting import employee_full_name

router = APIRouter(prefix="/access-requests", tags=["access-requests"], dependencies=[Depends(require_hr)])


def _row(request: AccessRequest, employee: Optional[Employee], db: Optional[Session] = None) -> AccessRequestRow:
    suggestion = None
    if employee is None and db is not None and request.status != STATUS_APPROVED:
        match = service.employee_for_email(db, request.email, work=request.auth_method == "MICROSOFT")
        if match is not None and service.is_active_employee(match):
            suggestion = EmployeeOption(id=match.id, employee_code=match.employee_code, name=employee_full_name(match))
    return AccessRequestRow(
        suggested_employee=suggestion,
        id=request.id, email=request.email, auth_method=request.auth_method, status=request.status,
        employee_id=request.employee_id,
        employee_code=employee.employee_code if employee else None,
        employee_name=employee_full_name(employee) if employee else None,
        employee_status=employee.status if employee else None,
        requested_at=request.requested_at, last_requested_at=request.last_requested_at,
        decided_at=request.decided_at, decided_by_username=request.decided_by_username,
        decision_reason=request.decision_reason,
    )


def _load(db: Session, request_id: int) -> AccessRequest:
    request = db.get(AccessRequest, request_id)
    if request is None:
        raise HTTPException(status_code=404, detail="Access request not found.")
    return request


def _respond(db: Session, request: AccessRequest) -> AccessRequestRow:
    return _row(request, db.get(Employee, request.employee_id) if request.employee_id else None, db)


@router.get("", response_model=AccessRequestList)
def list_access_requests(
    status: Optional[str] = None,
    auth_method: Optional[str] = None,
    db: Session = Depends(get_db),
):
    if status is not None and status.upper() not in ACCESS_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown status.")
    if auth_method is not None and auth_method.upper() not in AUTH_METHODS:
        raise HTTPException(status_code=400, detail="Unknown authentication method.")
    query = db.query(AccessRequest, Employee).outerjoin(Employee, Employee.id == AccessRequest.employee_id)
    if status:
        query = query.filter(AccessRequest.status == status.upper())
    if auth_method:
        query = query.filter(AccessRequest.auth_method == auth_method.upper())
    rows = query.order_by(AccessRequest.requested_at.desc(), AccessRequest.id.desc()).limit(500).all()
    pending = db.query(func.count(AccessRequest.id)).filter(AccessRequest.status == STATUS_PENDING).scalar()
    return AccessRequestList(items=[_row(r, e, db) for r, e in rows], pending_count=pending or 0)


@router.get("/{request_id:int}", response_model=AccessRequestDetail)
def get_access_request(request_id: int, db: Session = Depends(get_db)):
    access = _load(db, request_id)
    row = _respond(db, access)
    history = (
        db.query(AuditLog)
        .filter(AuditLog.entity_type == "access_request", AuditLog.entity_id == str(access.id))
        .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        .all()
    )
    return AccessRequestDetail(
        **row.model_dump(),
        history=[
            AccessHistoryEntry(action=h.action, summary=h.summary, actor_username=h.actor_username, created_at=h.created_at)
            for h in history
        ],
    )


@router.get("/employee-options")
def employee_options(search: str = "", db: Session = Depends(get_db)):
    """Active employees HR can link an unmatched email to."""
    query = db.query(Employee).filter(func.lower(Employee.status) == "active")
    term = search.strip().lower()
    if term:
        like = f"%{term}%"
        query = query.filter(
            func.lower(Employee.first_name).like(like) | func.lower(func.coalesce(Employee.last_name, "")).like(like)
            | func.lower(Employee.employee_code).like(like)
        )
    return [
        {"id": e.id, "employee_code": e.employee_code, "name": employee_full_name(e)}
        for e in query.order_by(Employee.employee_code).limit(25).all()
    ]


def _apply(db: Session, action, *args, **kwargs):
    try:
        action(db, *args, **kwargs)
    except service.AccessError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    db.commit()


@router.post("/{request_id}/approve", response_model=AccessRequestRow)
def approve_access_request(
    request_id: int, payload: ApproveRequest, request: Request,
    admin: AdminUser = Depends(require_hr), db: Session = Depends(get_db),
):
    access = _load(db, request_id)
    _apply(db, service.approve, access, admin, payload.employee_id, client_ip(request))
    return _respond(db, access)


@router.post("/{request_id}/reject", response_model=AccessRequestRow)
def reject_access_request(
    request_id: int, payload: DecisionRequest, request: Request,
    admin: AdminUser = Depends(require_hr), db: Session = Depends(get_db),
):
    access = _load(db, request_id)
    _apply(db, service.reject, access, admin, payload.reason, client_ip(request))
    return _respond(db, access)


@router.post("/{request_id}/revoke", response_model=AccessRequestRow)
def revoke_access_request(
    request_id: int, payload: DecisionRequest, request: Request,
    admin: AdminUser = Depends(require_hr), db: Session = Depends(get_db),
):
    access = _load(db, request_id)
    _apply(db, service.revoke, access, admin, payload.reason, client_ip(request))
    return _respond(db, access)
