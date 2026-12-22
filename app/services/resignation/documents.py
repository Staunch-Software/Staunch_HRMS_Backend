"""Relieving and experience letters: built from the employee's database
record, edited only in the permitted fields, and taken through the approval
chain HR generates -> reporting manager approves -> HR approves and
publishes. The PDF is stored on the document and served only to authorised
users; the employee can download it once it is PUBLISHED."""
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

from app.models.email import STATUS_QUEUED, STATUS_SENT
from app.models.resignation import (
    DA_APPROVED,
    DA_PUBLISHED,
    DA_REJECTED,
    DA_SENT,
    DOC_EXPERIENCE,
    DOC_LABELS,
    DOC_RELIEVING,
    DOC_TYPES,
    DS_DRAFT,
    DS_PENDING_HR,
    DS_PENDING_MANAGER,
    DS_PUBLISHED,
    DS_REJECTED_BY_HR,
    DS_REJECTED_BY_MANAGER,
    DS_SUPERSEDED,
    RS_HR_APPROVED,
    STAGE_HR,
    STAGE_MANAGER,
    STAGE_SUBMIT,
    STEP_SKIPPED,
    ResignationDocument,
    ResignationDocumentApproval,
    ResignationRequest,
)
from app.models.user import AdminUser
from app.services.final_settlement.calculate import service_parts
from app.services.payroll_settings import payslip_settings
from app.services.payslip.render import PayslipRenderError, html_to_pdf, logo_data_uri
from app.services.reporting import employee_full_name
from app.services.resignation import letter_email, notify
from app.services.resignation import workflow as flow
from app.services.resignation.workflow import ResignationError

TEMPLATES = Path(__file__).resolve().parent / "templates"
_env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))
TEMPLATE_FOR = {DOC_RELIEVING: "relieving_letter.html", DOC_EXPERIENCE: "experience_letter.html"}
PREFIX = {DOC_RELIEVING: "REL", DOC_EXPERIENCE: "EXP"}
EDITABLE_STATUSES = (DS_DRAFT, DS_REJECTED_BY_MANAGER, DS_REJECTED_BY_HR)
FIELD_NAMES = ("letter_date", "signatory_name", "signatory_designation", "additional_text")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fmt(value) -> Optional[str]:
    return value.strftime("%d %b %Y") if value else None


def reference_no(r: ResignationRequest, doc_type: str) -> str:
    return f"{PREFIX[doc_type]}/{r.request_no}"


def duration_label(start: Optional[date], end: Optional[date]) -> Optional[str]:
    if start is None or end is None or end < start:
        return None
    years, months, days = service_parts(start, end)
    parts = [f"{n} {unit}{'' if n == 1 else 's'}" for n, unit in ((years, "year"), (months, "month"), (days, "day"))
             if n]
    return ", ".join(parts) or "Less than a day"


def clean_fields(fields: dict) -> dict:
    """Only the permitted fields; blanks removed; the date as ISO text."""
    out = {}
    for name in FIELD_NAMES:
        value = fields.get(name)
        if isinstance(value, date):
            value = value.isoformat()
        if isinstance(value, str):
            value = value.strip()
        if value:
            out[name] = value
    return out


def letter_data(r: ResignationRequest, doc_type: str, fields: dict) -> dict:
    """Everything the letter shows, from the database record (never typed in)."""
    e = r.employee
    letter_date = fields.get("letter_date")
    try:
        letter_day = date.fromisoformat(letter_date) if letter_date else date.today()
    except ValueError:
        letter_day = date.today()
    return {
        "reference_no": reference_no(r, doc_type),
        "letter_date": _fmt(letter_day),
        "employee_name": employee_full_name(e) or e.employee_code,
        "employee_code": e.employee_code,
        "designation": e.designation.name if e.designation else None,
        "department": e.department.name if e.department else None,
        "date_of_joining": _fmt(e.date_of_joining),
        "resignation_date": _fmt(r.resignation_date),
        "approved_on": _fmt(r.hr_action_at.date()) if r.hr_action_at else None,
        "last_working_day": _fmt(r.confirmed_last_working_day),
        "duration": duration_label(e.date_of_joining, r.confirmed_last_working_day),
        "signatory_name": fields.get("signatory_name"),
        "signatory_designation": fields.get("signatory_designation"),
        "additional_text": fields.get("additional_text"),
    }


def render_pdf(db: Session, r: ResignationRequest, doc_type: str, fields: dict) -> bytes:
    settings = payslip_settings(db)
    address = [ln.strip() for ln in (settings.company_address or "").splitlines() if ln.strip()]
    company = {"name": settings.company_name, "address": address, "cin": settings.company_cin,
               "logo": logo_data_uri(settings)}
    html = _env.get_template(TEMPLATE_FOR[doc_type]).render(company=company, d=letter_data(r, doc_type, fields))
    try:
        return html_to_pdf(html)
    except PayslipRenderError:
        raise ResignationError("The letter PDF could not be generated.", 500) from None


# --- lookups --------------------------------------------------------------------

def get_document(r: ResignationRequest, doc_id: int) -> ResignationDocument:
    doc = next((d for d in r.documents if d.id == doc_id), None)
    if doc is None:
        raise ResignationError("Document not found.", 404)
    return doc


def _check_type(doc_type: str) -> None:
    if doc_type not in DOC_TYPES:
        raise ResignationError(f"doc_type must be one of {', '.join(DOC_TYPES)}.", 422)


def _require_ready(r: ResignationRequest) -> None:
    if r.status != RS_HR_APPROVED:
        raise ResignationError("Letters can be generated only for a resignation approved by HR whose exit is in "
                               "progress.", 409)
    if r.confirmed_last_working_day is None:
        raise ResignationError("Confirm the last working day first.", 409)
    pending = flow.pending_exit_items(r)
    if pending:
        raise ResignationError(f"Complete or waive the exit checklist first ({len(pending)} item(s) pending).", 409)


def _approval(doc: ResignationDocument, stage: str, action: str, user: Optional[AdminUser],
              remarks: Optional[str]) -> None:
    doc.approvals.append(ResignationDocumentApproval(
        stage=stage, action=action, actor_user_id=getattr(user, "id", None),
        actor_employee_id=getattr(user, "employee_id", None), actor_name=flow.actor_name(user), remarks=remarks))


def _event(db: Session, r: ResignationRequest, name: str, user: AdminUser, doc: ResignationDocument,
           remarks: Optional[str] = None, to_status: Optional[str] = None) -> None:
    flow.record_event(db, r, name, user, from_status=r.status, to_status=r.status, remarks=remarks,
                      summary=f"{name.replace('_', ' ').capitalize()}: {DOC_LABELS[doc.doc_type]} "
                              f"{doc.reference_no} v{doc.version} of {flow._label(r)}")


# --- HR: generate, edit, send ---------------------------------------------------

def preview(db: Session, r: ResignationRequest, doc_type: str, fields: dict) -> bytes:
    _check_type(doc_type)
    if r.confirmed_last_working_day is None:
        raise ResignationError("Confirm the last working day first.", 409)
    return render_pdf(db, r, doc_type, clean_fields(fields))


def generate(db: Session, r: ResignationRequest, user: AdminUser, doc_type: str, fields: dict) -> ResignationDocument:
    _check_type(doc_type)
    flow._not_self(user, r, "prepare the letters of")
    _require_ready(r)
    fields = clean_fields(fields)
    fields.setdefault("letter_date", date.today().isoformat())
    current = flow.active_documents(r).get(doc_type)
    version = 1
    if current is not None:
        if current.status not in EDITABLE_STATUSES:
            raise ResignationError(f"The {DOC_LABELS[doc_type]} is already {current.status.replace('_', ' ').lower()} "
                                   "and cannot be regenerated.", 409)
        current.status = DS_SUPERSEDED
        version = current.version + 1
    doc = ResignationDocument(
        resignation=r, doc_type=doc_type, version=version, status=DS_DRAFT, reference_no=reference_no(r, doc_type),
        fields=fields, pdf_data=render_pdf(db, r, doc_type, fields), generated_by=user.id, generated_at=_utcnow())
    db.add(doc)
    db.flush()
    _event(db, r, "DOCUMENT_GENERATED", user, doc)
    return doc


def update_fields(db: Session, r: ResignationRequest, user: AdminUser, doc: ResignationDocument,
                  fields: dict) -> ResignationDocument:
    flow._not_self(user, r, "prepare the letters of")
    _require_ready_for_edit(r)
    if doc.status not in EDITABLE_STATUSES:
        raise ResignationError("Only a draft or returned letter can be edited.", 409)
    fields = clean_fields(fields)
    fields.setdefault("letter_date", (doc.fields or {}).get("letter_date") or date.today().isoformat())
    doc.fields = fields
    doc.pdf_data = render_pdf(db, r, doc.doc_type, fields)
    doc.generated_by, doc.generated_at = user.id, _utcnow()
    doc.status = DS_DRAFT
    db.flush()
    _event(db, r, "DOCUMENT_EDITED", user, doc)
    return doc


def _require_ready_for_edit(r: ResignationRequest) -> None:
    if r.status != RS_HR_APPROVED:
        raise ResignationError("The exit is not in progress for this resignation.", 409)


def send_for_approval(db: Session, r: ResignationRequest, user: AdminUser) -> list[ResignationDocument]:
    flow._not_self(user, r, "prepare the letters of")
    _require_ready_for_edit(r)
    current = flow.active_documents(r)
    missing = [DOC_LABELS[t] for t in DOC_TYPES if t not in current]
    if missing:
        raise ResignationError(f"Generate the {' and the '.join(missing)} before sending for approval.", 409)
    drafts = [d for d in current.values() if d.status == DS_DRAFT]
    if not drafts:
        raise ResignationError("There is no draft letter to send for approval.", 409)
    skip_manager = r.manager_status == STEP_SKIPPED
    for doc in drafts:
        doc.sent_at = _utcnow()
        doc.status = DS_PENDING_HR if skip_manager else DS_PENDING_MANAGER
        doc.manager_action_by = doc.manager_action_at = doc.manager_remarks = None
        doc.hr_action_by = doc.hr_action_at = doc.hr_remarks = None
        _approval(doc, STAGE_SUBMIT, DA_SENT, user, None)
        _event(db, r, "DOCUMENT_SENT_FOR_APPROVAL", user, doc)
    db.flush()
    if not skip_manager:
        notify.documents_sent(db, r, user, drafts)
    return drafts


# --- manager --------------------------------------------------------------------

def manager_decide(db: Session, r: ResignationRequest, user: AdminUser, doc: ResignationDocument, approve: bool,
                   remarks: Optional[str]) -> ResignationDocument:
    if not flow.is_reporting_manager(user, r):
        raise ResignationError("Resignation not found.", 404)
    if doc.status != DS_PENDING_MANAGER:
        raise ResignationError(f"This letter is not awaiting manager approval (status {doc.status}).", 409)
    remarks = (remarks or "").strip() or None
    if not approve and remarks is None:
        raise ResignationError("Remarks are required to reject a document.", 422)
    doc.manager_action_by, doc.manager_action_at, doc.manager_remarks = user.id, _utcnow(), remarks
    doc.status = DS_PENDING_HR if approve else DS_REJECTED_BY_MANAGER
    _approval(doc, STAGE_MANAGER, DA_APPROVED if approve else DA_REJECTED, user, remarks)
    _event(db, r, "DOCUMENT_MANAGER_APPROVED" if approve else "DOCUMENT_MANAGER_REJECTED", user, doc, remarks)
    db.flush()
    notify.document_manager_decided(db, r, doc, user, approve)
    return doc


# --- HR final decision ----------------------------------------------------------

def hr_publish(db: Session, r: ResignationRequest, user: AdminUser, doc: ResignationDocument,
               remarks: Optional[str]) -> ResignationDocument:
    flow._not_self(user, r, "publish documents of")
    if doc.status != DS_PENDING_HR:
        raise ResignationError("Only a letter awaiting HR final approval can be published"
                               + (" (it is still with the manager)." if doc.status == DS_PENDING_MANAGER else "."), 409)
    remarks = (remarks or "").strip() or None
    doc.hr_action_by, doc.hr_action_at, doc.hr_remarks = user.id, _utcnow(), remarks
    doc.status = DS_PUBLISHED
    doc.published_at = doc.hr_action_at
    _approval(doc, STAGE_HR, DA_PUBLISHED, user, remarks)
    _event(db, r, "DOCUMENT_PUBLISHED", user, doc, remarks)
    db.flush()
    if flow.documents_published(r):
        notify.documents_published(db, r, user)
    letter_email.send(db, r, doc, user)
    return doc


def resend_email(db: Session, r: ResignationRequest, user: AdminUser, doc: ResignationDocument) -> str:
    """HR retry: queues the published letter's email again when it was never
    queued or failed. Returns the resulting state."""
    if doc.status != DS_PUBLISHED:
        raise ResignationError("Only a published letter can be emailed.", 409)
    current = letter_email.status(db, doc)["status"]
    if current in (STATUS_SENT, STATUS_QUEUED):
        raise ResignationError(f"The email is already {current.lower()}.", 409)
    state = letter_email.send(db, r, doc, user)
    if state != STATUS_QUEUED:
        raise ResignationError("The email could not be queued: check that the employee has an email address and "
                               "that email is on in Settings > Email.", 409)
    return state


def hr_reject(db: Session, r: ResignationRequest, user: AdminUser, doc: ResignationDocument,
              remarks: Optional[str]) -> ResignationDocument:
    flow._not_self(user, r, "reject documents of")
    if doc.status != DS_PENDING_HR:
        raise ResignationError("Only a letter awaiting HR final approval can be returned for correction.", 409)
    remarks = (remarks or "").strip() or None
    if remarks is None:
        raise ResignationError("Remarks are required to reject a document.", 422)
    doc.hr_action_by, doc.hr_action_at, doc.hr_remarks = user.id, _utcnow(), remarks
    doc.status = DS_REJECTED_BY_HR
    _approval(doc, STAGE_HR, DA_REJECTED, user, remarks)
    _event(db, r, "DOCUMENT_HR_REJECTED", user, doc, remarks)
    db.flush()
    return doc


def filename(r: ResignationRequest, doc: ResignationDocument) -> str:
    from app.services.payslip.render import safe_filename

    code = r.employee.employee_code if r.employee else r.employee_id
    return safe_filename(f"{DOC_LABELS[doc.doc_type].replace(' ', '_')}_{code}") + ".pdf"
