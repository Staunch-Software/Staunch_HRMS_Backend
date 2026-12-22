"""Resignation self-service: the employee's own resignation and letters, and
the reporting manager's approvals for their direct reports. Identity and
authority come from the signed-in login and the database relationships, never
from the request body."""
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.api.v1.me import get_current_employee
from app.core.db import get_db
from app.core.security import require_employee_user
from app.models.employee import Employee
from app.models.resignation import DS_DRAFT, DS_PUBLISHED, DS_SUPERSEDED, ResignationRequest
from app.models.user import AdminUser
from app.schemas.resignation import (
    RemarksBody,
    RequiredRemarksBody,
    ResignationCreate,
    ResignationDetail,
    ResignationFormInfo,
    ResignationSummary,
)
from app.services import audit
from app.services.resignation import documents as docs_service
from app.services.resignation import serialize
from app.services.resignation import workflow as flow
from app.services.resignation.workflow import ResignationError

router = APIRouter(prefix="/me", tags=["resignation (self-service)"], dependencies=[Depends(require_employee_user)])


def fail(exc: ResignationError):
    raise HTTPException(status_code=exc.status_code, detail=exc.message)


def run(db: Session, action: Callable):
    """One workflow step in one transaction: commit, or roll back on error."""
    try:
        result = action()
        db.commit()
        return result
    except ResignationError as exc:
        db.rollback()
        fail(exc)
    except Exception:
        db.rollback()
        raise


def locked(db: Session, resignation_id: int) -> Optional[ResignationRequest]:
    return db.query(ResignationRequest).filter(ResignationRequest.id == resignation_id).with_for_update().first()


def pdf_response(data: bytes, filename: str, inline: bool = False) -> Response:
    disposition = "inline" if inline else "attachment"
    return Response(content=data, media_type="application/pdf",
                    headers={"Content-Disposition": f'{disposition}; filename="{filename}"',
                             "Cache-Control": "no-store"})


# --- employee -------------------------------------------------------------------

def _own(db: Session, user: AdminUser, resignation_id: int, lock: bool = False) -> ResignationRequest:
    r = locked(db, resignation_id) if lock else db.get(ResignationRequest, resignation_id)
    if r is None or r.employee_id != user.employee_id:
        raise HTTPException(status_code=404, detail="Resignation not found.")
    return r


@router.get("/resignation/form-info", response_model=ResignationFormInfo)
def form_info(employee: Employee = Depends(get_current_employee), db: Session = Depends(get_db)):
    from datetime import date

    existing = flow.open_resignation(db, employee.id)
    return ResignationFormInfo(
        employee=serialize.employee_info(employee), submission_date=date.today(),
        default_notice_days=flow.default_notice_days(db),
        open_resignation_id=existing.id if existing else None,
        open_resignation_status=existing.status if existing else None,
        manager_approval_required=flow.eligible_manager(db, employee) is not None)


@router.get("/resignations", response_model=list[ResignationSummary])
def my_resignations(employee: Employee = Depends(get_current_employee), db: Session = Depends(get_db)):
    rows = (db.query(ResignationRequest).filter(ResignationRequest.employee_id == employee.id)
            .order_by(ResignationRequest.id.desc()).all())
    names = serialize.Names(db)
    return [ResignationSummary(**serialize.summary_fields(r, names, serialize.ROLE_EMPLOYEE)) for r in rows]


@router.post("/resignations", response_model=ResignationDetail, status_code=status.HTTP_201_CREATED)
def submit_resignation(payload: ResignationCreate, employee: Employee = Depends(get_current_employee),
                       user: AdminUser = Depends(require_employee_user), db: Session = Depends(get_db)):
    r = run(db, lambda: flow.submit(db, employee, user, payload.proposed_last_working_day, payload.reason,
                                    payload.comments))
    return serialize.detail(db, r, serialize.ROLE_EMPLOYEE, user)


@router.get("/resignations/{resignation_id}", response_model=ResignationDetail)
def my_resignation(resignation_id: int, user: AdminUser = Depends(require_employee_user),
                   db: Session = Depends(get_db)):
    return serialize.detail(db, _own(db, user, resignation_id), serialize.ROLE_EMPLOYEE, user)


@router.post("/resignations/{resignation_id}/withdraw", response_model=ResignationDetail)
def withdraw_resignation(resignation_id: int, payload: Optional[RemarksBody] = None,
                         user: AdminUser = Depends(require_employee_user), db: Session = Depends(get_db)):
    r = _own(db, user, resignation_id, lock=True)
    run(db, lambda: flow.withdraw(db, r, user, payload.remarks if payload else None))
    return serialize.detail(db, r, serialize.ROLE_EMPLOYEE, user)


@router.get("/resignations/{resignation_id}/documents/{doc_id}/download")
def download_my_document(resignation_id: int, doc_id: int, user: AdminUser = Depends(require_employee_user),
                         db: Session = Depends(get_db)):
    r = _own(db, user, resignation_id)
    doc = next((d for d in r.documents if d.id == doc_id), None)
    if doc is None or doc.status != DS_PUBLISHED or not doc.pdf_data:
        raise HTTPException(status_code=404, detail="Document not found.")
    audit.record(db, user, "resignation.document_download", entity_type="resignation_document", entity_id=doc.id,
                 employee_id=r.employee_id, summary=f"Downloaded {doc.reference_no} v{doc.version}")
    db.commit()
    return pdf_response(doc.pdf_data, docs_service.filename(r, doc))


# --- reporting manager ----------------------------------------------------------

def _team(db: Session, user: AdminUser, resignation_id: int, lock: bool = False) -> ResignationRequest:
    r = locked(db, resignation_id) if lock else db.get(ResignationRequest, resignation_id)
    if r is None or not flow.is_reporting_manager(user, r):
        raise HTTPException(status_code=404, detail="Resignation not found.")
    return r


@router.get("/team/resignations", response_model=list[ResignationSummary])
def team_resignations(user: AdminUser = Depends(require_employee_user), db: Session = Depends(get_db)):
    rows = (db.query(ResignationRequest).join(Employee, Employee.id == ResignationRequest.employee_id)
            .filter(Employee.reporting_manager_id == user.employee_id, Employee.id != user.employee_id)
            .order_by(ResignationRequest.id.desc()).all())
    names = serialize.Names(db)
    return [ResignationSummary(**serialize.summary_fields(r, names, serialize.ROLE_MANAGER)) for r in rows]


@router.get("/team/resignations/{resignation_id}", response_model=ResignationDetail)
def team_resignation(resignation_id: int, user: AdminUser = Depends(require_employee_user),
                     db: Session = Depends(get_db)):
    return serialize.detail(db, _team(db, user, resignation_id), serialize.ROLE_MANAGER, user)


@router.post("/team/resignations/{resignation_id}/approve", response_model=ResignationDetail)
def team_approve(resignation_id: int, payload: Optional[RemarksBody] = None,
                 user: AdminUser = Depends(require_employee_user), db: Session = Depends(get_db)):
    r = _team(db, user, resignation_id, lock=True)
    run(db, lambda: flow.manager_decide(db, r, user, True, payload.remarks if payload else None))
    return serialize.detail(db, r, serialize.ROLE_MANAGER, user)


@router.post("/team/resignations/{resignation_id}/reject", response_model=ResignationDetail)
def team_reject(resignation_id: int, payload: RequiredRemarksBody, user: AdminUser = Depends(require_employee_user),
                db: Session = Depends(get_db)):
    r = _team(db, user, resignation_id, lock=True)
    run(db, lambda: flow.manager_decide(db, r, user, False, payload.remarks))
    return serialize.detail(db, r, serialize.ROLE_MANAGER, user)


def _team_document(r: ResignationRequest, doc_id: int):
    doc = next((d for d in r.documents if d.id == doc_id), None)
    if doc is None or doc.status in (DS_DRAFT, DS_SUPERSEDED):
        raise HTTPException(status_code=404, detail="Document not found.")
    return doc


@router.get("/team/resignations/{resignation_id}/documents/{doc_id}/preview")
def team_document_preview(resignation_id: int, doc_id: int, user: AdminUser = Depends(require_employee_user),
                          db: Session = Depends(get_db)):
    r = _team(db, user, resignation_id)
    doc = _team_document(r, doc_id)
    if not doc.pdf_data:
        raise HTTPException(status_code=404, detail="Document not found.")
    return pdf_response(doc.pdf_data, docs_service.filename(r, doc), inline=True)


@router.post("/team/resignations/{resignation_id}/documents/{doc_id}/approve", response_model=ResignationDetail)
def team_document_approve(resignation_id: int, doc_id: int, payload: Optional[RemarksBody] = None,
                          user: AdminUser = Depends(require_employee_user), db: Session = Depends(get_db)):
    r = _team(db, user, resignation_id, lock=True)
    doc = _team_document(r, doc_id)
    run(db, lambda: docs_service.manager_decide(db, r, user, doc, True, payload.remarks if payload else None))
    return serialize.detail(db, r, serialize.ROLE_MANAGER, user)


@router.post("/team/resignations/{resignation_id}/documents/{doc_id}/reject", response_model=ResignationDetail)
def team_document_reject(resignation_id: int, doc_id: int, payload: RequiredRemarksBody,
                         user: AdminUser = Depends(require_employee_user), db: Session = Depends(get_db)):
    r = _team(db, user, resignation_id, lock=True)
    doc = _team_document(r, doc_id)
    run(db, lambda: docs_service.manager_decide(db, r, user, doc, False, payload.remarks))
    return serialize.detail(db, r, serialize.ROLE_MANAGER, user)
