"""Appointment Letter HR and employee self-service endpoints."""

import base64
import hmac
import re
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from jose import JWTError, jwt
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import require_employee_user, require_hr
from app.models.appointment_letter import (
    LETTER_DRAFT, LETTER_PENDING_MANAGER, LETTER_PUBLISHED, LETTER_REJECTED,
    SOURCE_TEMPLATE, SOURCE_UPLOAD, TEMPLATE_APPROVED, AppointmentLetter, AppointmentLetterEvent,
    AppointmentLetterTemplate, AppointmentLetterVersion,
)
from app.models.employee import Employee
from app.models.user import AdminUser
from app.services import audit
from app.services.appointment_letter import delivery, hr_input, payroll_compensation, provisioning, workflow
from app.services.appointment_letter.hr_input import AppointmentLetterValidationError
from app.services.appointment_letter.preview import (
    _preview_signing_key, generate_draft_pdf, preview_draft_pdf, submit_previewed_draft,
)
from app.services.appointment_letter.render import AppointmentLetterRenderError, render_template_preview_pdf
from app.services.appointment_letter.storage import (
    AppointmentLetterStorageError, lock_draft_version, read_appointment_letter_pdf,
    replace_draft_appointment_letter_pdf, store_appointment_letter_pdf,
    snapshot_checksum,
)
from app.services.appointment_letter.template_service import (
    AppointmentLetterTemplateError, snapshot_approved_template,
)
from app.services.appointment_letter.version_service import (
    AppointmentLetterVersionError, create_draft_version,
)
from app.services.payroll_settings import payslip_settings

router = APIRouter(prefix="/appointment-letters", tags=["appointment letters"])
me_router = APIRouter(prefix="/me/appointment-letters", tags=["appointment letters"])
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_UNSAFE_PDF_NAMES = frozenset({
    "/A", "/AA", "/AcroForm", "/AF", "/EmbeddedFiles", "/EF", "/ImportData",
    "/JavaScript", "/JS", "/Launch", "/OpenAction", "/RichMedia", "/RichMediaContent",
    "/SubmitForm", "/URI", "/XFA",
})


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    employee_id: int = Field(gt=0)
    source_type: str = SOURCE_TEMPLATE
    template_id: int | None = Field(default=None, gt=0)
    compensation: dict[str, Any]
    terms: dict[str, Any]

    @model_validator(mode="after")
    def validate_source(self):
        if self.source_type not in (SOURCE_TEMPLATE, SOURCE_UPLOAD):
            raise ValueError("Source must be TEMPLATE or UPLOAD.")
        if (self.source_type == SOURCE_TEMPLATE) != (self.template_id is not None):
            raise ValueError("A template is required only for template-based drafts.")
        return self


class SubmitInput(BaseModel):
    manager_employee_id: int = Field(gt=0)
    preview_token: str = Field(min_length=1)
    manager_override_reason: str | None = Field(default=None, max_length=1000)


class DecisionInput(BaseModel):
    approve: bool
    comment: str | None = Field(default=None, max_length=1000)


class ManagerDecisionInput(DecisionInput):
    preview_token: str = Field(min_length=1)


def _version(db: Session, version_id: int) -> AppointmentLetterVersion:
    version = db.get(AppointmentLetterVersion, version_id)
    if version is None:
        raise HTTPException(404, "Appointment Letter version not found")
    return version


def _serialize(version: AppointmentLetterVersion) -> dict:
    quarantine_reason = None
    if version.status != LETTER_DRAFT:
        binding = version.pdf_snapshot_sha256
        if not isinstance(binding, str) or re.fullmatch(r"[a-f0-9]{64}", binding) is None:
            quarantine_reason = "Submitted PDF snapshot binding is missing or invalid."
        elif not hmac.compare_digest(binding, snapshot_checksum(version)):
            quarantine_reason = "Submitted PDF does not match the saved snapshots."
    return {
        "id": version.id, "letter_id": version.letter_id,
        "employee_id": version.letter.employee_id, "version_number": version.version_number,
        "status": version.status, "source_type": version.source_type, "template_id": version.template_id,
        "template_version_number": version.template_version_number,
        "supersedes_version_id": version.supersedes_version_id,
        "employee": version.employee_details_snapshot,
        "compensation": version.compensation_snapshot, "terms": version.employment_terms_snapshot,
        "has_pdf": version.pdf_storage_key is not None, "pdf_sha256": version.pdf_sha256,
        "pdf_filename": version.pdf_filename, "pdf_size_bytes": version.pdf_size_bytes,
        "quarantine_reason": quarantine_reason,
        "manager_employee_id": version.assigned_manager_employee_id,
        "manager_comment": version.manager_comment, "hr_comment": version.hr_comment,
        "created_by": version.created_by_name_snapshot,
        "created_at": version.created_at, "updated_at": version.updated_at,
        "submitted_at": version.submitted_at, "published_at": version.published_at,
    }


def _error(exc: Exception) -> None:
    raise HTTPException(status_code=409, detail=str(exc)) from exc


def _invalid(exc: AppointmentLetterValidationError) -> None:
    raise HTTPException(status_code=422, detail=exc.detail()) from exc


def _validate_pdf_objects(pdf: PdfReader) -> None:
    seen = set()
    stack = [(pdf.trailer, 0)]
    while stack:
        obj, depth = stack.pop()
        if depth > 100 or len(seen) > 50000:
            raise HTTPException(422, "The PDF object structure is too complex")
        if isinstance(obj, IndirectObject):
            obj = obj.get_object()
        if isinstance(obj, NameObject) and str(obj) in _UNSAFE_PDF_NAMES:
            raise HTTPException(422, "The PDF contains an unsupported active feature")
        if isinstance(obj, (DictionaryObject, ArrayObject)):
            if id(obj) in seen:
                continue
            seen.add(id(obj))
            if isinstance(obj, DictionaryObject):
                if any(str(key) in _UNSAFE_PDF_NAMES for key in obj):
                    raise HTTPException(422, "The PDF contains an unsupported active feature")
                stack.extend((value, depth + 1) for value in obj.values())
            else:
                stack.extend((value, depth + 1) for value in obj)


@router.get("/templates")
def templates(db: Session = Depends(get_db)):
    rows = db.query(AppointmentLetterTemplate).filter(
        AppointmentLetterTemplate.status == TEMPLATE_APPROVED,
        AppointmentLetterTemplate.approved_at.isnot(None),
        AppointmentLetterTemplate.approved_by_username.isnot(None),
    ).order_by(AppointmentLetterTemplate.name, AppointmentLetterTemplate.version_number).all()
    return [{
        "id": t.id, "name": t.name, "version_number": t.version_number, "status": t.status,
        "template_code": t.template_code, "content_sha256": t.content_sha256,
        "approved_by": t.approved_by_username, "approved_at": t.approved_at,
    } for t in rows]


@router.get("/templates/standard")
def standard_template(response: Response, db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    """The built-in wording, previewed with sample values and this company's details, and whether
    this company's HR has approved it."""
    approved = provisioning.standard_template_status(db)
    try:
        pdf = render_template_preview_pdf(provisioning.load_template_content(), provisioning.SAMPLE_EMPLOYEE,
                                          provisioning.SAMPLE_COMPENSATION, provisioning.SAMPLE_TERMS,
                                          payslip_settings(db))
    except AppointmentLetterRenderError as exc:
        _error(exc)
    response.headers["Cache-Control"] = "no-store"
    return {"name": provisioning.TEMPLATE_NAME, "approved": approved is not None,
            "version_number": approved.version_number if approved else None,
            "approved_by": approved.approved_by_username if approved else None,
            "approved_at": approved.approved_at if approved else None,
            "pdf_base64": base64.b64encode(pdf).decode("ascii")}


@router.post("/templates/standard/approve")
def approve_standard_template(db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    """HR approves the built-in wording for this company; the login is recorded as approver."""
    try:
        result = provisioning.provision_initial_template(db, actor)
    except provisioning.TemplateProvisioningError as exc:
        raise HTTPException(409, str(exc)) from exc
    db.commit()
    return {"id": result.template.id, "version_number": result.template.version_number, "action": result.action}


class TemplatePreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    employee_id: int = Field(gt=0)
    compensation: dict[str, Any] = Field(default_factory=dict)
    terms: dict[str, Any] = Field(default_factory=dict)


@router.post("/templates/{template_id}/preview")
def preview_template(template_id: int, payload: TemplatePreviewInput, response: Response,
                     db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    """Render an approved template with the current, unsaved form values. Nothing is stored."""
    template = db.get(AppointmentLetterTemplate, template_id)
    if (template is None or template.status != TEMPLATE_APPROVED or template.approved_at is None
            or not (template.approved_by_username or "").strip()):
        raise HTTPException(404, "Approved template not found")
    employee = _employee_or_404(db, payload.employee_id)
    snapshot = hr_input.employee_snapshot(employee)
    try:
        compensation = hr_input.normalize_compensation(
            payroll_compensation.verified_reference(db, employee, payload.compensation), snapshot)
    except AppointmentLetterValidationError:
        compensation = {}
    try:
        pdf = render_template_preview_pdf(template.content, snapshot, compensation, payload.terms,
                                          payslip_settings(db))
    except AppointmentLetterRenderError as exc:
        _error(exc)
    response.headers["Cache-Control"] = "no-store"
    return {"pdf_base64": base64.b64encode(pdf).decode("ascii"), "template_version": template.version_number,
            "compensation_included": bool(compensation)}


def _employee_or_404(db: Session, employee_id: int) -> Employee:
    employee = db.get(Employee, employee_id)
    if employee is None:
        raise HTTPException(404, "Employee not found")
    return employee


@router.get("/employees/{employee_id}/context")
def employee_context(employee_id: int, db: Session = Depends(get_db)):
    """Latest Employee Master details for the letter form; read-only."""
    employee = _employee_or_404(db, employee_id)
    snapshot = hr_input.employee_snapshot(employee)
    open_letter = hr_input.open_letter_for_employee(db, employee.id)
    return {
        "employee_id": employee.id,
        "employee": snapshot,
        "missing_fields": hr_input.missing_employee_fields(snapshot),
        "approvers": hr_input.approver_candidates(db, employee),
        "open_letter": None if open_letter is None else {
            "id": open_letter.id, "version_number": open_letter.version_number,
            "status": open_letter.status,
        },
        "ctc_policy": hr_input.CTC_POLICY,
    }


@router.get("/employees/{employee_id}/payroll-structure")
def payroll_structure(employee_id: int, as_of: date | None = None, profile_id: int | None = None,
                      db: Session = Depends(get_db)):
    """Compensation from Payroll (pay profile, else salary structure) as of the letter's effective date.

    Read-only: HR reviews the values and they are frozen into the draft on save. A later or earlier
    profile is only used when HR passes its `profile_id` explicitly.
    """
    employee = _employee_or_404(db, employee_id)
    return payroll_compensation.resolve_compensation(db, employee, as_of, profile_id)

@router.get("")
def list_versions(db: Session = Depends(get_db)):
    return [_serialize(v) for v in db.query(AppointmentLetterVersion).order_by(
        AppointmentLetterVersion.id.desc()
    ).all()]


@router.get("/{version_id}")
def get_version(version_id: int, db: Session = Depends(get_db)):
    version = _version(db, version_id)
    result = _serialize(version)
    events = db.query(AppointmentLetterEvent).filter(
        AppointmentLetterEvent.version_id == version.id
    ).order_by(AppointmentLetterEvent.id).all()
    result["events"] = [{
        "action": e.action, "actor": e.actor_username, "comment": e.comment,
        "created_at": e.created_at, "from_status": e.from_status, "to_status": e.to_status,
    } for e in events]
    result["versions"] = [{
        "id": v.id, "version_number": v.version_number, "status": v.status,
        "created_at": v.created_at, "updated_at": v.updated_at,
        "supersedes_version_id": v.supersedes_version_id,
    } for v in sorted(version.letter.versions, key=lambda v: v.version_number)]
    return result


def _new_draft(db: Session, actor: AdminUser, payload: DraftInput,
               letter: AppointmentLetter, number: int,
               predecessor: int | None = None) -> AppointmentLetterVersion:
    employee = db.get(Employee, payload.employee_id)
    if employee is None or letter.employee_id != payload.employee_id:
        raise HTTPException(404, "Employee not found for this letter")
    snapshot = hr_input.employee_snapshot(employee)
    compensation, terms = _checked_inputs(payload, snapshot, db, employee)
    version = AppointmentLetterVersion(
        letter_id=letter.id, version_number=number, status=LETTER_DRAFT,
        source_type=payload.source_type, created_by_user_id=actor.id,
        supersedes_version_id=predecessor, employee_details_snapshot=snapshot,
        compensation_snapshot=compensation, employment_terms_snapshot=terms,
    )
    if payload.template_id is not None:
        snapshot_approved_template(db, version, payload.template_id)
    create_draft_version(db, version)
    db.add(AppointmentLetterEvent(
        version_id=version.id, actor_user_id=actor.id, actor_username=actor.username,
        action="DRAFT_CREATED", to_status=LETTER_DRAFT,
    ))
    audit.record(db, actor, "appointment_letter.draft_created",
                 entity_type="appointment_letter_version", entity_id=version.id,
                 employee_id=employee.id, summary="Created Appointment Letter draft")
    db.flush()
    return version


def _checked_inputs(payload: DraftInput, snapshot: dict, db: Session, employee: Employee) -> tuple[dict, dict]:
    """Backend validation of HR input; template drafts need the full structured data."""
    try:
        hr_input.require_employee_fields(snapshot)
        if payload.source_type == SOURCE_TEMPLATE:
            compensation = payroll_compensation.verified_reference(db, employee, payload.compensation)
            return hr_input.validate_template_inputs(snapshot, compensation, payload.terms)
        return payload.compensation, payload.terms
    except AppointmentLetterValidationError as exc:
        _invalid(exc)


@router.post("", status_code=201)
def create_draft(payload: DraftInput, db: Session = Depends(get_db),
                 actor: AdminUser = Depends(require_hr)):
    if db.query(Employee.id).filter(Employee.id == payload.employee_id).with_for_update().first() is None:
        raise HTTPException(404, "Employee not found")
    existing = hr_input.open_letter_for_employee(db, payload.employee_id)
    if existing is not None:
        raise HTTPException(409, (
            f"This employee already has an Appointment Letter in progress (version "
            f"{existing.version_number}, {existing.status}). Open it instead of creating another."
        ))
    try:
        letter = AppointmentLetter(employee_id=payload.employee_id, created_by_user_id=actor.id)
        db.add(letter)
        db.flush()
        version = _new_draft(db, actor, payload, letter, 1)
        db.commit()
        return _serialize(version)
    except (AppointmentLetterTemplateError, AppointmentLetterVersionError) as exc:
        db.rollback()
        _error(exc)
    except HTTPException:
        db.rollback()
        raise


@router.post("/{version_id}/correction", status_code=201)
def correction(version_id: int, payload: DraftInput, db: Session = Depends(get_db),
               actor: AdminUser = Depends(require_hr)):
    predecessor = _version(db, version_id)
    letter = db.query(AppointmentLetter).filter(
        AppointmentLetter.id == predecessor.letter_id
    ).with_for_update().one()
    db.refresh(predecessor)
    if predecessor.status != LETTER_REJECTED:
        raise HTTPException(409, "Only a rejected version can be corrected")
    number = db.query(func.max(AppointmentLetterVersion.version_number)).filter(
        AppointmentLetterVersion.letter_id == letter.id
    ).scalar() + 1
    try:
        version = _new_draft(db, actor, payload, letter, number, predecessor.id)
        db.commit()
        return _serialize(version)
    except (AppointmentLetterTemplateError, AppointmentLetterVersionError) as exc:
        db.rollback()
        _error(exc)
    except HTTPException:
        db.rollback()
        raise


@router.put("/{version_id}")
def edit_draft(version_id: int, payload: DraftInput, db: Session = Depends(get_db),
               actor: AdminUser = Depends(require_hr)):
    try:
        version = lock_draft_version(db, version_id)
        if version.letter.employee_id != payload.employee_id:
            raise HTTPException(409, "A draft cannot be moved to another employee")
        if version.source_type != payload.source_type:
            raise HTTPException(409, "A draft's source cannot be changed")
        employee = db.get(Employee, payload.employee_id)
        if employee is None:
            raise HTTPException(404, "Employee not found")
        snapshot = hr_input.employee_snapshot(employee)
        compensation, terms = _checked_inputs(payload, snapshot, db, employee)
        if payload.template_id is not None and version.template_id != payload.template_id:
            snapshot_approved_template(db, version, payload.template_id)
        version.employee_details_snapshot = snapshot
        version.compensation_snapshot = compensation
        version.employment_terms_snapshot = terms
        db.add(AppointmentLetterEvent(
            version_id=version.id, actor_user_id=actor.id, actor_username=actor.username,
            action="DRAFT_UPDATED", from_status=LETTER_DRAFT, to_status=LETTER_DRAFT,
        ))
        audit.record(db, actor, "appointment_letter.draft_updated",
                     entity_type="appointment_letter_version", entity_id=version.id,
                     employee_id=employee.id, summary="Updated Appointment Letter draft")
        db.commit()
        return _serialize(version)
    except (AppointmentLetterTemplateError, AppointmentLetterStorageError) as exc:
        db.rollback()
        _error(exc)
    except HTTPException:
        db.rollback()
        raise


@router.post("/{version_id}/generate")
def generate(version_id: int, db: Session = Depends(get_db),
             actor: AdminUser = Depends(require_hr)):
    try:
        version = generate_draft_pdf(db, version_id, payslip_settings(db), "appointment-letter.pdf")
        db.add(AppointmentLetterEvent(
            version_id=version.id, actor_user_id=actor.id, actor_username=actor.username,
            action="PDF_GENERATED", from_status=LETTER_DRAFT, to_status=LETTER_DRAFT,
        ))
        audit.record(db, actor, "appointment_letter.pdf_generated",
                     entity_type="appointment_letter_version", entity_id=version.id,
                     employee_id=version.letter.employee_id, summary="Generated Appointment Letter PDF")
        db.commit()
        return _serialize(version)
    except (AppointmentLetterStorageError, AppointmentLetterRenderError,
            AppointmentLetterTemplateError) as exc:
        db.rollback()
        _error(exc)

@router.post("/{version_id}/upload")
def upload_pdf(version_id: int, file: UploadFile = File(...),
               db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    if file.content_type != "application/pdf":
        raise HTTPException(415, "Only application/pdf uploads are accepted")
    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "The PDF exceeds the 10 MiB upload limit")
    if not content.startswith(b"%PDF-") or not content.rstrip().endswith(b"%%EOF"):
        raise HTTPException(422, "The uploaded file is not a complete PDF")
    try:
        pdf = PdfReader(BytesIO(content), strict=True)
        if pdf.is_encrypted or len(pdf.pages) < 1:
            raise HTTPException(422, "The PDF must be unencrypted and contain a page")
        _validate_pdf_objects(pdf)
    except (PdfReadError, ValueError, OSError, RecursionError, KeyError, IndexError,
            TypeError, OverflowError) as exc:
        raise HTTPException(422, "The uploaded PDF is invalid or corrupted") from exc
    try:
        version = lock_draft_version(db, version_id)
        save = replace_draft_appointment_letter_pdf if version.pdf_storage_key else store_appointment_letter_pdf
        version = save(db, version_id, content, file.filename or "")
        db.add(AppointmentLetterEvent(
            version_id=version.id, actor_user_id=actor.id, actor_username=actor.username,
            action="PDF_UPLOADED", from_status=LETTER_DRAFT, to_status=LETTER_DRAFT,
        ))
        audit.record(db, actor, "appointment_letter.pdf_uploaded",
                     entity_type="appointment_letter_version", entity_id=version.id,
                     employee_id=version.letter.employee_id, summary="Uploaded Appointment Letter PDF")
        db.commit()
        return _serialize(version)
    except AppointmentLetterStorageError as exc:
        db.rollback()
        _error(exc)


@router.get("/{version_id}/preview")
def hr_preview(version_id: int, response: Response, db: Session = Depends(get_db),
               actor: AdminUser = Depends(require_hr)):
    try:
        preview = preview_draft_pdf(db, version_id, actor)
        response.headers["Cache-Control"] = "no-store"
        return {"pdf_base64": base64.b64encode(preview.pdf_bytes).decode("ascii"),
                "preview_token": preview.token, "sha256": preview.sha256}
    except (AppointmentLetterStorageError, AppointmentLetterTemplateError) as exc:
        _error(exc)


@router.post("/{version_id}/submit")
def submit(version_id: int, payload: SubmitInput, db: Session = Depends(get_db),
           actor: AdminUser = Depends(require_hr)):
    try:
        version = _version(db, version_id)
        employee = version.letter.employee
        hr_input.revalidate_draft(version)
        is_exception = hr_input.check_approver(
            db, employee, payload.manager_employee_id, payload.manager_override_reason
        )
        version = submit_previewed_draft(
            db, version_id, actor, payload.manager_employee_id, payload.preview_token
        )
        if is_exception:
            reason = payload.manager_override_reason.strip()
            db.add(AppointmentLetterEvent(
                version_id=version.id, actor_user_id=actor.id, actor_username=actor.username,
                action="APPROVER_EXCEPTION",
                comment=reason, details={
                    "reporting_manager_id": employee.reporting_manager_id,
                    "assigned_manager_id": payload.manager_employee_id,
                },
            ))
            audit.record(db, actor, "appointment_letter.approver_exception",
                         entity_type="appointment_letter_version", entity_id=version.id,
                         employee_id=employee.id, summary="HR assigned a non-reporting-manager approver",
                         details={"reason": reason})
        db.commit()
        return _serialize(version)
    except AppointmentLetterValidationError as exc:
        db.rollback()
        _invalid(exc)
    except (AppointmentLetterStorageError, AppointmentLetterTemplateError) as exc:
        db.rollback()
        _error(exc)


@router.post("/{version_id}/decision")
def hr_decide(version_id: int, payload: DecisionInput, db: Session = Depends(get_db),
              actor: AdminUser = Depends(require_hr)):
    try:
        version = workflow.hr_decision(db, version_id, actor, payload.approve, payload.comment)
        db.commit()
        return _serialize(version)
    except (workflow.AppointmentLetterWorkflowError, AppointmentLetterStorageError) as exc:
        db.rollback()
        _error(exc)


@router.post("/{version_id}/publish")
def publish(version_id: int, db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    try:
        version = workflow.publish(db, version_id, actor)
        db.commit()
        return _serialize(version)
    except (workflow.AppointmentLetterWorkflowError, AppointmentLetterStorageError) as exc:
        db.rollback()
        _error(exc)


@router.get("/{version_id}/email-status")
def email_status(version_id: int, db: Session = Depends(get_db)):
    return delivery.status(db, _version(db, version_id))


@router.post("/{version_id}/email/retry")
def email_retry(version_id: int, db: Session = Depends(get_db), actor: AdminUser = Depends(require_hr)):
    version = _version(db, version_id)
    try:
        delivery.retry(db, version, actor)
        db.commit()
    except delivery.AppointmentLetterDeliveryError as exc:
        db.commit()
        _error(exc)
    return delivery.status(db, version)


def _pdf_response(db: Session, version: AppointmentLetterVersion) -> Response:
    try:
        content = read_appointment_letter_pdf(db, version)
    except AppointmentLetterStorageError as exc:
        _error(exc)
    return Response(content, media_type="application/pdf", headers={
        "Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="{version.pdf_filename}"',
    })


@router.get("/{version_id}/pdf")
def hr_pdf(version_id: int, db: Session = Depends(get_db)):
    return _pdf_response(db, _version(db, version_id))


@me_router.get("/pending")
def manager_pending(db: Session = Depends(get_db), actor: AdminUser = Depends(require_employee_user)):
    rows = db.query(AppointmentLetterVersion).filter(
        AppointmentLetterVersion.assigned_manager_employee_id == actor.employee_id,
        AppointmentLetterVersion.status == LETTER_PENDING_MANAGER,
    ).order_by(AppointmentLetterVersion.id.desc()).all()
    return [_serialize(v) for v in rows]


def _manager_locked(db: Session, version_id: int, actor: AdminUser) -> AppointmentLetterVersion:
    version = workflow._lock_version(db, version_id)
    if actor.employee_id is None or version.assigned_manager_employee_id != actor.employee_id:
        raise HTTPException(404, "Appointment Letter not found")
    if actor.employee_id == version.letter.employee_id:
        raise HTTPException(403, "Managers cannot decide their own Appointment Letter")
    if version.status != LETTER_PENDING_MANAGER:
        raise HTTPException(409, "Appointment Letter is not pending manager review")
    return version


def _manager_claims(version: AppointmentLetterVersion, actor: AdminUser) -> dict:
    return {
        "purpose": "appointment-letter-manager-preview", "version_id": version.id,
        "actor_id": actor.id, "token_version": actor.token_version or 0,
        "storage_key": version.pdf_storage_key, "sha256": version.pdf_sha256,
        "snapshot_sha256": version.pdf_snapshot_sha256,
    }


@me_router.get("/{version_id}/review")
def manager_review(version_id: int, response: Response, db: Session = Depends(get_db),
                   actor: AdminUser = Depends(require_employee_user)):
    try:
        version = _manager_locked(db, version_id, actor)
        content = read_appointment_letter_pdf(db, version)
        claims = _manager_claims(version, actor)
        claims["exp"] = datetime.now(timezone.utc) + timedelta(minutes=30)
        token = jwt.encode(claims, _preview_signing_key(), algorithm="HS256")
        response.headers["Cache-Control"] = "no-store"
        return {"pdf_base64": base64.b64encode(content).decode("ascii"), "preview_token": token}
    except (workflow.AppointmentLetterWorkflowError, AppointmentLetterStorageError) as exc:
        _error(exc)


@me_router.post("/{version_id}/decision")
def manager_decide(version_id: int, payload: ManagerDecisionInput, db: Session = Depends(get_db),
                   actor: AdminUser = Depends(require_employee_user)):
    try:
        version = _manager_locked(db, version_id, actor)
        try:
            claims = jwt.decode(payload.preview_token, _preview_signing_key(),
                                algorithms=["HS256"], options={"require_exp": True})
        except JWTError as exc:
            raise HTTPException(409, "Review the submitted PDF again") from exc
        if any(claims.get(k) != v for k, v in _manager_claims(version, actor).items()):
            raise HTTPException(409, "Review the submitted PDF again")
        read_appointment_letter_pdf(db, version)
        version = workflow.manager_decision(db, version_id, actor, payload.approve, payload.comment)
        db.commit()
        return {"id": version.id, "status": version.status}
    except (workflow.AppointmentLetterWorkflowError, AppointmentLetterStorageError) as exc:
        db.rollback()
        _error(exc)


@me_router.get("")
def employee_letters(db: Session = Depends(get_db), actor: AdminUser = Depends(require_employee_user)):
    rows = db.query(AppointmentLetterVersion).join(AppointmentLetter).filter(
        AppointmentLetter.employee_id == actor.employee_id,
        AppointmentLetterVersion.status == LETTER_PUBLISHED,
    ).order_by(AppointmentLetterVersion.id.desc()).all()
    return [{"id": v.id, "version_number": v.version_number, "published_at": v.published_at} for v in rows]


@me_router.get("/{version_id}/pdf")
def employee_pdf(version_id: int, db: Session = Depends(get_db),
                 actor: AdminUser = Depends(require_employee_user)):
    version = db.query(AppointmentLetterVersion).join(AppointmentLetter).filter(
        AppointmentLetterVersion.id == version_id,
        AppointmentLetter.employee_id == actor.employee_id,
        AppointmentLetterVersion.status == LETTER_PUBLISHED,
    ).one_or_none()
    if version is None:
        raise HTTPException(404, "Appointment Letter not found")
    return _pdf_response(db, version)
