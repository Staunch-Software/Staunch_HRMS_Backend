"""Request and response shapes of the resignation / exit module (the API
contract used by the Employee Portal, the manager screens and the HR Portal)."""
from datetime import date, datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_TEXT = 4000


def _clean(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value or None


class _Body(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


# --- requests ---------------------------------------------------------------------

class ResignationCreate(_Body):
    proposed_last_working_day: date
    reason: str = Field(min_length=1, max_length=MAX_TEXT)
    comments: Optional[str] = Field(default=None, max_length=MAX_TEXT)


class RemarksBody(_Body):
    remarks: Optional[str] = Field(default=None, max_length=MAX_TEXT)

    @field_validator("remarks")
    @classmethod
    def _blank_to_none(cls, value):
        return _clean(value)


class RequiredRemarksBody(_Body):
    """Rejections: the remarks are mandatory."""
    remarks: str = Field(min_length=1, max_length=MAX_TEXT)


class HrApproveBody(RemarksBody):
    # Defaults to the employee's proposed last working day.
    confirmed_last_working_day: Optional[date] = None
    # Defaults to the Final Settlement setting "default notice days".
    notice_period_days: Optional[int] = Field(default=None, ge=0, le=365)
    # Defaults to the resignation date.
    notice_start_date: Optional[date] = None


class ExitDetailsUpdate(RemarksBody):
    confirmed_last_working_day: Optional[date] = None
    notice_period_days: Optional[int] = Field(default=None, ge=0, le=365)
    notice_start_date: Optional[date] = None


class ExitItemCreate(_Body):
    category: str
    title: str = Field(min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=MAX_TEXT)
    responsible_employee_id: Optional[int] = None
    responsible_name: Optional[str] = Field(default=None, max_length=150)


class ExitItemUpdate(_Body):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=MAX_TEXT)
    responsible_employee_id: Optional[int] = None
    responsible_name: Optional[str] = Field(default=None, max_length=150)
    status: Optional[str] = None
    remarks: Optional[str] = Field(default=None, max_length=MAX_TEXT)


class DocumentFields(_Body):
    """The parts of a letter HR may edit. Employee and employment details
    always come from the database."""
    letter_date: Optional[date] = None
    signatory_name: Optional[str] = Field(default=None, max_length=150)
    signatory_designation: Optional[str] = Field(default=None, max_length=150)
    additional_text: Optional[str] = Field(default=None, max_length=1500)


class DocumentGenerate(_Body):
    doc_type: str
    fields: DocumentFields = Field(default_factory=DocumentFields)


class DocumentPreview(DocumentGenerate):
    pass


class DocumentFieldsUpdate(_Body):
    fields: DocumentFields


# --- responses --------------------------------------------------------------------

class _Read(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class EmployeeInfo(_Read):
    id: int
    code: str
    name: str
    department: Optional[str] = None
    designation: Optional[str] = None
    reporting_manager_id: Optional[int] = None
    reporting_manager_name: Optional[str] = None
    date_of_joining: Optional[date] = None


class StepInfo(_Read):
    # PENDING / APPROVED / REJECTED / SKIPPED
    status: str
    actor_name: Optional[str] = None
    acted_at: Optional[datetime] = None
    remarks: Optional[str] = None


class StageRead(_Read):
    key: str
    label: str
    # COMPLETED / ACTIVE / WAITING / REJECTED / NOT_STARTED / SKIPPED
    status: str
    completed_at: Optional[datetime] = None
    actor_name: Optional[str] = None
    remarks: Optional[str] = None
    detail: Optional[str] = None


class ExitItemRead(_Read):
    id: int
    category: str
    category_label: str
    title: str
    description: Optional[str] = None
    responsible_employee_id: Optional[int] = None
    responsible_name: Optional[str] = None
    status: str
    completed_at: Optional[datetime] = None
    completed_by_name: Optional[str] = None
    remarks: Optional[str] = None


class SettlementBrief(_Read):
    id: int
    status: str
    status_label: str
    last_working_day: date
    net_payable: float
    paid_on: Optional[date] = None


class DocumentApprovalRead(_Read):
    id: int
    stage: str
    action: str
    actor_name: Optional[str] = None
    remarks: Optional[str] = None
    created_at: datetime


class DocumentRead(_Read):
    id: int
    doc_type: str
    label: str
    version: int
    status: str
    status_label: str
    reference_no: str
    fields: DocumentFields
    # Read-only values the letter is built from (name, code, dates ...).
    data: dict[str, Any] = {}
    generated_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    manager_action_at: Optional[datetime] = None
    manager_remarks: Optional[str] = None
    hr_action_at: Optional[datetime] = None
    hr_remarks: Optional[str] = None
    published_at: Optional[datetime] = None
    can_download: bool = False
    # HR only: delivery of the published letter's email (QUEUED, SENT, FAILED, NOT_SENT).
    email_status: Optional[str] = None
    email_to: Optional[str] = None
    email_error: Optional[str] = None
    can_send_email: bool = False
    approvals: list[DocumentApprovalRead] = []


class EventRead(_Read):
    id: int
    event: str
    from_status: Optional[str] = None
    to_status: Optional[str] = None
    actor_name: Optional[str] = None
    remarks: Optional[str] = None
    created_at: datetime


class ResignationSummary(_Read):
    id: int
    request_no: str
    status: str
    status_label: str
    employee: EmployeeInfo
    submitted_at: datetime
    resignation_date: date
    proposed_last_working_day: date
    confirmed_last_working_day: Optional[date] = None
    notice_period_days: Optional[int] = None
    notice_start_date: Optional[date] = None
    notice_end_date: Optional[date] = None
    manager: StepInfo
    hr: StepInfo
    # For the caller: a decision is waiting for them.
    needs_my_action: bool = False
    documents_pending_my_review: int = 0
    documents_published: bool = False


class ResignationDetail(ResignationSummary):
    reason: str
    comments: Optional[str] = None
    current_stage: str
    stages: list[StageRead]
    exit_items: list[ExitItemRead]
    final_settlement: Optional[SettlementBrief] = None
    documents: list[DocumentRead]
    events: list[EventRead]
    # What the caller can do now, derived from the same rules the API enforces.
    actions: dict[str, bool] = {}
    # HR view: what still blocks "Complete exit".
    exit_blockers: list[str] = []
    withdrawn_reason: Optional[str] = None
    exit_completed_at: Optional[datetime] = None
    exit_remarks: Optional[str] = None


class ResignationFormInfo(_Read):
    """Pre-filled, read-only identity block of the Raise Resignation form."""
    employee: EmployeeInfo
    submission_date: date
    default_notice_days: int
    open_resignation_id: Optional[int] = None
    open_resignation_status: Optional[str] = None
    manager_approval_required: bool


class ResignationCounts(_Read):
    all: int = 0
    pending_manager: int = 0
    pending_hr: int = 0
    approved: int = 0
    rejected: int = 0
    completed: int = 0
    documents_awaiting_hr: int = 0
