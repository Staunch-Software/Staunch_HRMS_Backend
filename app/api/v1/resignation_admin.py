"""Resignation management for HR: every request company-wide, the final
approval, the exit checklist and notice details, and the relieving /
experience letters through to publishing."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.api.v1.me_resignation import fail, locked, pdf_response, run
from app.core.db import get_db
from app.core.security import require_hr
from app.models.employee import Employee
from app.models.resignation import (
    DS_PENDING_HR,
    DS_SUPERSEDED,
    RS_EXIT_COMPLETED,
    RS_HR_APPROVED,
    RS_PENDING_HR,
    RS_PENDING_MANAGER,
    RS_REJECTED_BY_HR,
    RS_REJECTED_BY_MANAGER,
    ResignationDocument,
    ResignationRequest,
)
from app.models.user import AdminUser
from app.schemas.resignation import (
    DocumentFieldsUpdate,
    DocumentGenerate,
    DocumentPreview,
    ExitDetailsUpdate,
    ExitItemCreate,
    ExitItemUpdate,
    HrApproveBody,
    RemarksBody,
    RequiredRemarksBody,
    ResignationCounts,
    ResignationDetail,
    ResignationSummary,
)
from app.services.resignation import documents as docs_service
from app.services.resignation import serialize
from app.services.resignation import workflow as flow
from app.services.resignation.workflow import ResignationError

router = APIRouter(prefix="/resignations", tags=["resignation (HR)"])

VIEWS = {
    "all": None,
    "pending_manager": (RS_PENDING_MANAGER,),
    "pending_hr": (RS_PENDING_HR,),
    "approved": (RS_HR_APPROVED,),
    "rejected": (RS_REJECTED_BY_MANAGER, RS_REJECTED_BY_HR),
    "completed": (RS_EXIT_COMPLETED,),
}
HR = serialize.ROLE_HR


def _get(db: Session, resignation_id: int, lock: bool = False) -> ResignationRequest:
    r = locked(db, resignation_id) if lock else db.get(ResignationRequest, resignation_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Resignation not found.")
    return r


def _detail(db: Session, r: ResignationRequest, user: AdminUser) -> ResignationDetail:
    return serialize.detail(db, r, HR, user)


def _doc(r: ResignationRequest, doc_id: int) -> ResignationDocument:
    try:
        return docs_service.get_document(r, doc_id)
    except ResignationError as exc:
        fail(exc)


def _documents_query(db: Session):
    return (db.query(ResignationRequest).join(ResignationDocument, ResignationDocument.resignation_id == ResignationRequest.id)
            .filter(ResignationRequest.status == RS_HR_APPROVED, ResignationDocument.status != DS_SUPERSEDED))


@router.get("", response_model=list[ResignationSummary])
def list_resignations(view: str = Query("all"), search: Optional[str] = None, db: Session = Depends(get_db)):
    if view != "documents" and view not in VIEWS:
        raise HTTPException(status_code=400, detail=f"view must be one of {', '.join([*VIEWS, 'documents'])}.")
    if view == "documents":
        query = _documents_query(db).distinct()
    else:
        query = db.query(ResignationRequest)
        if VIEWS[view]:
            query = query.filter(ResignationRequest.status.in_(VIEWS[view]))
    term = (search or "").strip()
    if term:
        like = f"%{term.lower()}%"
        query = query.join(Employee, Employee.id == ResignationRequest.employee_id)
        query = query.filter(or_(func.lower(Employee.employee_code).like(like), func.lower(Employee.first_name).like(like),
                                 func.lower(func.coalesce(Employee.last_name, "")).like(like),
                                 func.lower(ResignationRequest.request_no).like(like)))
    names = serialize.Names(db)
    return [ResignationSummary(**serialize.summary_fields(r, names, HR))
            for r in query.order_by(ResignationRequest.id.desc()).all()]


@router.get("/counts", response_model=ResignationCounts)
def counts(db: Session = Depends(get_db)):
    by_status = dict(db.query(ResignationRequest.status, func.count(ResignationRequest.id))
                     .group_by(ResignationRequest.status).all())
    awaiting = (db.query(func.count(func.distinct(ResignationDocument.resignation_id)))
                .filter(ResignationDocument.status == DS_PENDING_HR).scalar() or 0)
    return ResignationCounts(
        all=sum(by_status.values()), pending_manager=by_status.get(RS_PENDING_MANAGER, 0),
        pending_hr=by_status.get(RS_PENDING_HR, 0), approved=by_status.get(RS_HR_APPROVED, 0),
        rejected=by_status.get(RS_REJECTED_BY_MANAGER, 0) + by_status.get(RS_REJECTED_BY_HR, 0),
        completed=by_status.get(RS_EXIT_COMPLETED, 0), documents_awaiting_hr=awaiting)


@router.get("/{resignation_id}", response_model=ResignationDetail)
def get_resignation(resignation_id: int, user: AdminUser = Depends(require_hr), db: Session = Depends(get_db)):
    return _detail(db, _get(db, resignation_id), user)


@router.post("/{resignation_id}/approve", response_model=ResignationDetail)
def approve(resignation_id: int, payload: Optional[HrApproveBody] = None, user: AdminUser = Depends(require_hr),
            db: Session = Depends(get_db)):
    body = payload or HrApproveBody()
    r = _get(db, resignation_id, lock=True)
    run(db, lambda: flow.hr_approve(db, r, user, body.remarks, body.confirmed_last_working_day,
                                    body.notice_period_days, body.notice_start_date))
    return _detail(db, r, user)


@router.post("/{resignation_id}/reject", response_model=ResignationDetail)
def reject(resignation_id: int, payload: RequiredRemarksBody, user: AdminUser = Depends(require_hr),
           db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    run(db, lambda: flow.hr_reject(db, r, user, payload.remarks))
    return _detail(db, r, user)


@router.put("/{resignation_id}/exit-details", response_model=ResignationDetail)
def update_exit_details(resignation_id: int, payload: ExitDetailsUpdate, user: AdminUser = Depends(require_hr),
                        db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    run(db, lambda: flow.update_exit_details(db, r, user, payload.remarks, payload.confirmed_last_working_day,
                                             payload.notice_period_days, payload.notice_start_date))
    return _detail(db, r, user)


# --- exit checklist ---------------------------------------------------------------

@router.post("/{resignation_id}/exit-items", response_model=ResignationDetail, status_code=201)
def add_exit_item(resignation_id: int, payload: ExitItemCreate, user: AdminUser = Depends(require_hr),
                  db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    run(db, lambda: flow.add_exit_item(db, r, user, payload.category, payload.title, payload.description,
                                       payload.responsible_employee_id, payload.responsible_name))
    return _detail(db, r, user)


@router.put("/{resignation_id}/exit-items/{item_id}", response_model=ResignationDetail)
def update_exit_item(resignation_id: int, item_id: int, payload: ExitItemUpdate, user: AdminUser = Depends(require_hr),
                     db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    run(db, lambda: flow.update_exit_item(db, r, user, item_id, payload.model_dump(exclude_unset=True)))
    return _detail(db, r, user)


@router.delete("/{resignation_id}/exit-items/{item_id}", response_model=ResignationDetail)
def delete_exit_item(resignation_id: int, item_id: int, user: AdminUser = Depends(require_hr),
                     db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    run(db, lambda: flow.delete_exit_item(db, r, user, item_id))
    return _detail(db, r, user)


# --- letters ----------------------------------------------------------------------

@router.post("/{resignation_id}/documents/preview")
def preview_document(resignation_id: int, payload: DocumentPreview, user: AdminUser = Depends(require_hr),
                     db: Session = Depends(get_db)):
    r = _get(db, resignation_id)
    try:
        data = docs_service.preview(db, r, payload.doc_type, payload.fields.model_dump())
    except ResignationError as exc:
        fail(exc)
    return pdf_response(data, f"{payload.doc_type.title()}_preview.pdf", inline=True)


@router.post("/{resignation_id}/documents", response_model=ResignationDetail, status_code=201)
def generate_document(resignation_id: int, payload: DocumentGenerate, user: AdminUser = Depends(require_hr),
                      db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    run(db, lambda: docs_service.generate(db, r, user, payload.doc_type, payload.fields.model_dump()))
    return _detail(db, r, user)


@router.post("/{resignation_id}/documents/send-for-approval", response_model=ResignationDetail)
def send_documents(resignation_id: int, user: AdminUser = Depends(require_hr), db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    run(db, lambda: docs_service.send_for_approval(db, r, user))
    return _detail(db, r, user)


@router.put("/{resignation_id}/documents/{doc_id}", response_model=ResignationDetail)
def update_document(resignation_id: int, doc_id: int, payload: DocumentFieldsUpdate,
                    user: AdminUser = Depends(require_hr), db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    doc = _doc(r, doc_id)
    run(db, lambda: docs_service.update_fields(db, r, user, doc, payload.fields.model_dump()))
    return _detail(db, r, user)


@router.get("/{resignation_id}/documents/{doc_id}/pdf")
def document_pdf(resignation_id: int, doc_id: int, db: Session = Depends(get_db)):
    r = _get(db, resignation_id)
    doc = _doc(r, doc_id)
    if not doc.pdf_data:
        raise HTTPException(status_code=404, detail="Document not found.")
    return pdf_response(doc.pdf_data, docs_service.filename(r, doc), inline=True)


@router.post("/{resignation_id}/documents/{doc_id}/publish", response_model=ResignationDetail)
def publish_document(resignation_id: int, doc_id: int, payload: Optional[RemarksBody] = None,
                     user: AdminUser = Depends(require_hr), db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    doc = _doc(r, doc_id)
    run(db, lambda: docs_service.hr_publish(db, r, user, doc, payload.remarks if payload else None))
    return _detail(db, r, user)


@router.post("/{resignation_id}/documents/{doc_id}/send-email", response_model=ResignationDetail)
def send_document_email(resignation_id: int, doc_id: int, user: AdminUser = Depends(require_hr),
                        db: Session = Depends(get_db)):
    """Retry for a published letter whose email was never queued (no address,
    email off) or failed."""
    r = _get(db, resignation_id, lock=True)
    doc = _doc(r, doc_id)
    run(db, lambda: docs_service.resend_email(db, r, user, doc))
    return _detail(db, r, user)


@router.post("/{resignation_id}/documents/{doc_id}/reject", response_model=ResignationDetail)
def reject_document(resignation_id: int, doc_id: int, payload: RequiredRemarksBody,
                    user: AdminUser = Depends(require_hr), db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    doc = _doc(r, doc_id)
    run(db, lambda: docs_service.hr_reject(db, r, user, doc, payload.remarks))
    return _detail(db, r, user)


@router.post("/{resignation_id}/complete-exit", response_model=ResignationDetail)
def complete_exit(resignation_id: int, payload: Optional[RemarksBody] = None, user: AdminUser = Depends(require_hr),
                  db: Session = Depends(get_db)):
    r = _get(db, resignation_id, lock=True)
    run(db, lambda: flow.complete_exit(db, r, user, payload.remarks if payload else None))
    return _detail(db, r, user)
