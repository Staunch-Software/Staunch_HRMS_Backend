"""Request and response shapes of the bank account change module (Employee
Portal and HR Portal). Account numbers only ever leave the API masked."""
import re
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.bank_change import DOC_TYPES
from app.schemas.employee import IFSC_RE

MAX_TEXT = 1000
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]*$")
ACCOUNT_RE = re.compile(r"^[0-9]{9,18}$")
BANK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,&'()\-/]*$")


def _clean(value: Optional[str]) -> Optional[str]:
    value = " ".join((value or "").split())
    return value or None


class _Body(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


# --- requests ---------------------------------------------------------------------

class BankChangeSubmit(_Body):
    """The multipart form fields of a submission (the file is validated separately)."""
    account_holder_name: str = Field(min_length=2, max_length=150)
    bank_name: str = Field(min_length=2, max_length=150)
    account_number: str = Field(min_length=1, max_length=30)
    confirm_account_number: str = Field(min_length=1, max_length=30)
    ifsc_code: str = Field(min_length=1, max_length=20)
    branch_name: str = Field(min_length=2, max_length=150)
    document_type: str
    employee_remarks: Optional[str] = Field(default=None, max_length=MAX_TEXT)

    @field_validator("account_holder_name")
    @classmethod
    def _holder(cls, value: str) -> str:
        value = _clean(value) or ""
        if not NAME_RE.match(value):
            raise ValueError("Account holder name may contain only letters, spaces, dots, hyphens and apostrophes.")
        return value

    @field_validator("bank_name", "branch_name")
    @classmethod
    def _text(cls, value: str) -> str:
        value = _clean(value) or ""
        if len(value) < 2 or not BANK_RE.match(value):
            raise ValueError("Bank and branch names may contain only letters, digits, spaces and . , & ' ( ) - /")
        return value

    @field_validator("account_number", "confirm_account_number")
    @classmethod
    def _digits(cls, value: str) -> str:
        value = value.replace(" ", "")
        if not ACCOUNT_RE.match(value):
            raise ValueError("Account number must be 9 to 18 digits.")
        return value

    @field_validator("ifsc_code")
    @classmethod
    def _ifsc(cls, value: str) -> str:
        value = value.strip().upper()
        if not IFSC_RE.match(value):
            raise ValueError("IFSC code format seems incorrect (for example SBIN0001234).")
        return value

    @field_validator("document_type")
    @classmethod
    def _doc_type(cls, value: str) -> str:
        value = value.strip().upper()
        if value not in DOC_TYPES:
            raise ValueError("Choose cancelled cheque, bank passbook or bank statement as the document type.")
        return value

    @field_validator("employee_remarks")
    @classmethod
    def _remarks(cls, value: Optional[str]) -> Optional[str]:
        return _clean(value)

    @model_validator(mode="after")
    def _match(self):
        if self.account_number != self.confirm_account_number:
            raise ValueError("Account number and confirm account number do not match.")
        return self


class RemarksBody(_Body):
    remarks: Optional[str] = Field(default=None, max_length=MAX_TEXT)

    @field_validator("remarks")
    @classmethod
    def _blank_to_none(cls, value: Optional[str]) -> Optional[str]:
        return _clean(value)


class RequiredRemarksBody(_Body):
    """Rejections: the reason is mandatory."""
    remarks: str = Field(min_length=1, max_length=MAX_TEXT)


# --- responses --------------------------------------------------------------------

class BankDetailsMasked(BaseModel):
    account_holder_name: Optional[str] = None
    bank_name: Optional[str] = None
    account_number_masked: Optional[str] = None
    ifsc_code: Optional[str] = None
    branch_name: Optional[str] = None
    account_type: Optional[str] = None


class MyBankDetails(BaseModel):
    has_bank_account: bool
    bank_account: Optional[BankDetailsMasked] = None
    pending_request_id: Optional[int] = None
    pending_request_no: Optional[str] = None


class BankChangeSummary(BaseModel):
    """One row of the employee's history; HR rows add the employee columns."""
    id: int
    request_no: str
    status: str
    status_label: str
    submitted_at: datetime
    reviewed_at: Optional[datetime] = None
    bank_name: str
    account_holder_name: str
    account_number_masked: str
    ifsc_code: str
    branch_name: str
    hr_remarks: Optional[str] = None
    employee_id: Optional[int] = None
    employee_name: Optional[str] = None
    employee_code: Optional[str] = None
    department: Optional[str] = None
    current_bank_name: Optional[str] = None


class BankChangeEmployeeInfo(BaseModel):
    id: int
    code: str
    name: str
    department: Optional[str] = None
    designation: Optional[str] = None
    work_email: Optional[str] = None
    personal_email: Optional[str] = None
    mobile_number: Optional[str] = None
    date_of_joining: Optional[str] = None


class BankChangeDocument(BaseModel):
    document_type: str
    document_type_label: str
    file_name: str
    content_type: str
    size: int


class BankChangeEmailStatus(BaseModel):
    id: int
    category: Optional[str] = None
    status: str
    attempts: int
    last_error: Optional[str] = None
    sent_at: Optional[datetime] = None


class BankChangeDetail(BaseModel):
    id: int
    request_no: str
    status: str
    status_label: str
    submitted_at: datetime
    reviewed_at: Optional[datetime] = None
    reviewed_by_name: Optional[str] = None
    employee_remarks: Optional[str] = None
    hr_remarks: Optional[str] = None
    employee: Optional[BankChangeEmployeeInfo] = None
    existing_bank: Optional[BankDetailsMasked] = None
    new_bank: BankDetailsMasked
    document: BankChangeDocument
    can_decide: bool = False
    emails: list[BankChangeEmailStatus] = []


class BankChangeCounts(BaseModel):
    total: int
    pending: int
    approved: int
    rejected: int
