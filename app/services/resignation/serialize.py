"""Read models of the resignation module for the three audiences. The
employee sees only published letters, the reporting manager the letters that
reached them, HR everything. `actions` mirror the rules the API enforces."""
from typing import Optional

from sqlalchemy.orm import Session, object_session

from app.models.email import STATUS_FAILED
from app.models.final_settlement import FinalSettlement
from app.models.resignation import (
    CATEGORY_LABELS,
    DOC_LABELS,
    DOC_TYPES,
    DS_DRAFT,
    DS_LABELS,
    DS_PENDING_HR,
    DS_PENDING_MANAGER,
    DS_PUBLISHED,
    DS_SUPERSEDED,
    RS_HR_APPROVED,
    RS_LABELS,
    RS_PENDING_HR,
    RS_PENDING_MANAGER,
    ResignationDocument,
    ResignationRequest,
)
from app.models.user import AdminUser
from app.schemas.resignation import (
    DocumentApprovalRead,
    DocumentFields,
    DocumentRead,
    EmployeeInfo,
    EventRead,
    ExitItemRead,
    ResignationDetail,
    ResignationSummary,
    SettlementBrief,
    StageRead,
    StepInfo,
)
from app.services.reporting import employee_full_name
from app.services.resignation import documents as docs_service
from app.services.resignation import letter_email
from app.services.resignation import stages as stages_service
from app.services.resignation import workflow as flow

ROLE_EMPLOYEE, ROLE_MANAGER, ROLE_HR = "employee", "manager", "hr"
SETTLEMENT_LABELS = {
    "DRAFT": "Draft", "PENDING_APPROVAL": "Pending approval", "APPROVED": "Approved", "PAID": "Paid",
    "CANCELLED": "Cancelled",
}


class Names:
    """Login id -> display name, looked up once per response."""

    def __init__(self, db: Session):
        self.db = db
        self.cache: dict = {}

    def __call__(self, user_id: Optional[int]) -> Optional[str]:
        if user_id is None:
            return None
        if user_id not in self.cache:
            self.cache[user_id] = flow.actor_name(self.db.get(AdminUser, user_id))
        return self.cache[user_id]


def employee_info(e) -> EmployeeInfo:
    manager = e.reporting_manager
    return EmployeeInfo(
        id=e.id, code=e.employee_code, name=employee_full_name(e) or e.employee_code,
        department=e.department.name if e.department else None,
        designation=e.designation.name if e.designation else None,
        reporting_manager_id=e.reporting_manager_id, reporting_manager_name=employee_full_name(manager),
        date_of_joining=e.date_of_joining)


def visible_documents(r: ResignationRequest, role: str) -> list[ResignationDocument]:
    if role == ROLE_HR:
        return list(r.documents)
    if role == ROLE_MANAGER:
        return [d for d in r.documents if d.status not in (DS_DRAFT, DS_SUPERSEDED)]
    return [d for d in r.documents if d.status == DS_PUBLISHED]


def document_read(r: ResignationRequest, doc: ResignationDocument, role: str) -> DocumentRead:
    fields = doc.fields or {}
    approvals = [] if role == ROLE_EMPLOYEE else [DocumentApprovalRead.model_validate(a) for a in doc.approvals]
    email = {}
    if role == ROLE_HR and doc.status == DS_PUBLISHED:
        info = letter_email.status(object_session(doc), doc)
        email = dict(email_status=info["status"], email_to=info["to"], email_error=info["error"],
                     can_send_email=info["status"] in (letter_email.NOT_SENT, STATUS_FAILED))
    return DocumentRead(
        **email,
        id=doc.id, doc_type=doc.doc_type, label=DOC_LABELS[doc.doc_type], version=doc.version, status=doc.status,
        status_label=DS_LABELS.get(doc.status, doc.status), reference_no=doc.reference_no,
        fields=DocumentFields(**{k: v for k, v in fields.items() if k in docs_service.FIELD_NAMES}),
        data=docs_service.letter_data(r, doc.doc_type, fields) if r.confirmed_last_working_day else {},
        generated_at=doc.generated_at if role != ROLE_EMPLOYEE else None, sent_at=doc.sent_at if role != ROLE_EMPLOYEE else None,
        manager_action_at=doc.manager_action_at, manager_remarks=doc.manager_remarks if role != ROLE_EMPLOYEE else None,
        hr_action_at=doc.hr_action_at, hr_remarks=doc.hr_remarks if role != ROLE_EMPLOYEE else None,
        published_at=doc.published_at,
        can_download=bool(doc.pdf_data) and (doc.status == DS_PUBLISHED if role == ROLE_EMPLOYEE else True),
        approvals=approvals)


def _step(r: ResignationRequest, names: Names, who: str) -> StepInfo:
    if who == "manager":
        return StepInfo(status=r.manager_status, actor_name=names(r.manager_action_by), acted_at=r.manager_action_at,
                        remarks=r.manager_remarks)
    return StepInfo(status=r.hr_status, actor_name=names(r.hr_action_by), acted_at=r.hr_action_at, remarks=r.hr_remarks)


def _pending_review(r: ResignationRequest, role: str) -> int:
    wanted = DS_PENDING_MANAGER if role == ROLE_MANAGER else DS_PENDING_HR if role == ROLE_HR else None
    return sum(1 for d in flow.active_documents(r).values() if d.status == wanted) if wanted else 0


def summary_fields(r: ResignationRequest, names: Names, role: str) -> dict:
    pending_docs = _pending_review(r, role)
    needs = ((role == ROLE_MANAGER and r.status == RS_PENDING_MANAGER)
             or (role == ROLE_HR and r.status == RS_PENDING_HR) or pending_docs > 0)
    return dict(
        id=r.id, request_no=r.request_no, status=r.status, status_label=RS_LABELS.get(r.status, r.status),
        employee=employee_info(r.employee), submitted_at=r.created_at, resignation_date=r.resignation_date,
        proposed_last_working_day=r.proposed_last_working_day,
        confirmed_last_working_day=r.confirmed_last_working_day, notice_period_days=r.notice_period_days,
        notice_start_date=r.notice_start_date, notice_end_date=r.notice_end_date,
        manager=_step(r, names, "manager"), hr=_step(r, names, "hr"), needs_my_action=needs,
        documents_pending_my_review=pending_docs, documents_published=flow.documents_published(r))


def summary(db: Session, r: ResignationRequest, role: str) -> ResignationSummary:
    return ResignationSummary(**summary_fields(r, Names(db), role))


def _actions(db: Session, r: ResignationRequest, role: str, user: AdminUser, blockers: list[str]) -> dict:
    if role == ROLE_EMPLOYEE:
        return {"can_withdraw": r.status in (RS_PENDING_MANAGER, RS_PENDING_HR)}
    if role == ROLE_MANAGER:
        return {"can_decide": r.status == RS_PENDING_MANAGER and flow.is_reporting_manager(user, r),
                "can_review_documents": _pending_review(r, role) > 0}
    own = user.employee_id is not None and user.employee_id == r.employee_id
    in_exit = r.status == RS_HR_APPROVED
    current = flow.active_documents(r)
    ready_for_docs = in_exit and r.confirmed_last_working_day is not None and not flow.pending_exit_items(r)
    return {
        "can_approve": r.status == RS_PENDING_HR and not own,
        "can_reject": r.status == RS_PENDING_HR and not own,
        "can_edit_exit_details": in_exit and not own,
        "can_manage_exit_items": in_exit and not own,
        "can_generate_documents": ready_for_docs and not own and all(
            current.get(t) is None or current[t].status in docs_service.EDITABLE_STATUSES for t in DOC_TYPES),
        "can_send_documents": in_exit and not own and len(current) == len(DOC_TYPES)
                              and any(d.status == DS_DRAFT for d in current.values()),
        "can_publish_documents": any(d.status == DS_PENDING_HR for d in current.values()) and not own,
        "can_start_settlement": in_exit and flow.settlement_required()
                                and flow.latest_settlement(db, r.employee_id) is None,
        "can_complete_exit": in_exit and not own and not blockers,
    }


def settlement_brief(db: Session, r: ResignationRequest) -> Optional[SettlementBrief]:
    if r.status not in (RS_HR_APPROVED, "EXIT_COMPLETED"):
        return None
    s: Optional[FinalSettlement] = flow.latest_settlement(db, r.employee_id)
    if s is None:
        return None
    return SettlementBrief(id=s.id, status=s.status, status_label=SETTLEMENT_LABELS.get(s.status, s.status),
                           last_working_day=s.last_working_day, net_payable=float(s.net_payable or 0),
                           paid_on=s.paid_on)


def detail(db: Session, r: ResignationRequest, role: str, user: AdminUser) -> ResignationDetail:
    names = Names(db)
    stages, current = stages_service.build_stages(db, r, names)
    blockers = flow.exit_blockers(db, r) if role == ROLE_HR and r.status == RS_HR_APPROVED else []
    items = [ExitItemRead(
        id=i.id, category=i.category, category_label=CATEGORY_LABELS[i.category], title=i.title,
        description=i.description, responsible_employee_id=i.responsible_employee_id,
        responsible_name=i.responsible_name or employee_full_name(i.responsible), status=i.status,
        completed_at=i.completed_at, completed_by_name=names(i.completed_by), remarks=i.remarks) for i in r.exit_items]
    def _shown(event: str) -> bool:
        if role == ROLE_HR:
            return True
        if event.startswith("EXIT_ITEM"):
            return False
        return role == ROLE_MANAGER or not event.startswith("DOCUMENT_") or event == "DOCUMENT_PUBLISHED"

    events = [EventRead(id=e.id, event=e.event, from_status=e.from_status, to_status=e.to_status,
                        actor_name=e.actor_name, remarks=e.remarks, created_at=e.created_at)
              for e in r.events if _shown(e.event)]
    fields = summary_fields(r, names, role)
    return ResignationDetail(
        **fields, reason=r.reason, comments=r.comments, current_stage=current,
        stages=[StageRead(**s) for s in stages], exit_items=items, final_settlement=settlement_brief(db, r),
        documents=[document_read(r, d, role) for d in visible_documents(r, role)], events=events,
        actions=_actions(db, r, role, user, blockers), exit_blockers=blockers, withdrawn_reason=r.withdrawn_reason,
        exit_completed_at=r.exit_completed_at, exit_remarks=r.exit_remarks)
