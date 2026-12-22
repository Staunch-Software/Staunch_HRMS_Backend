"""Response building for bank change requests. Account numbers are always
masked here; the only unmasked copies live encrypted in the database."""
from typing import Optional

from sqlalchemy.orm import Session

from app.core.crypto import decrypt_str, encrypt_str, last_digits
from app.models.bank_change import BC_APPROVED, BC_PENDING_HR, BC_REJECTED, DOC_LABELS, BankChangeRequest
from app.models.email import EmailMessage
from app.models.employee import Employee, EmployeeBankAccount
from app.schemas.bank_change import (
    BankChangeDetail,
    BankChangeDocument,
    BankChangeEmailStatus,
    BankChangeEmployeeInfo,
    BankChangeSummary,
    BankDetailsMasked,
)
from app.services.reporting import employee_full_name

STATUS_LABELS = {BC_PENDING_HR: "Pending HR approval", BC_APPROVED: "Approved", BC_REJECTED: "Rejected"}
EMAIL_RELATED_TYPE = "bank_change"


def mask_account(value) -> Optional[str]:
    """XXXX1234: the last four digits only."""
    if value is None:
        return None
    return f"XXXX{last_digits(value) or ''}"


def primary_account(db: Session, employee_id: int) -> Optional[EmployeeBankAccount]:
    return (
        db.query(EmployeeBankAccount)
        .filter(EmployeeBankAccount.employee_id == employee_id, EmployeeBankAccount.is_active.is_(True))
        .order_by(EmployeeBankAccount.id.desc())
        .first()
    )


def account_snapshot(account: Optional[EmployeeBankAccount]) -> Optional[dict]:
    """The stored form of the previous details: the account number stays encrypted."""
    if account is None:
        return None
    return {
        "account_holder_name": account.account_holder_name,
        "bank_name": account.bank_name,
        "account_number": encrypt_str(account.account_number),
        "ifsc_code": account.ifsc_code,
        "branch_name": account.branch_name,
        "account_type": account.account_type,
    }


def masked_from_account(account: Optional[EmployeeBankAccount]) -> Optional[BankDetailsMasked]:
    if account is None:
        return None
    return BankDetailsMasked(
        account_holder_name=account.account_holder_name, bank_name=account.bank_name,
        account_number_masked=mask_account(account.account_number), ifsc_code=account.ifsc_code,
        branch_name=account.branch_name, account_type=account.account_type,
    )


def masked_from_snapshot(snapshot: Optional[dict]) -> Optional[BankDetailsMasked]:
    if not snapshot:
        return None
    return BankDetailsMasked(
        account_holder_name=snapshot.get("account_holder_name"), bank_name=snapshot.get("bank_name"),
        account_number_masked=mask_account(decrypt_str(snapshot.get("account_number"))),
        ifsc_code=snapshot.get("ifsc_code"), branch_name=snapshot.get("branch_name"),
        account_type=snapshot.get("account_type"),
    )


def new_details(r: BankChangeRequest) -> BankDetailsMasked:
    return BankDetailsMasked(
        account_holder_name=r.new_account_holder_name, bank_name=r.new_bank_name,
        account_number_masked=mask_account(r.new_account_number), ifsc_code=r.new_ifsc_code,
        branch_name=r.new_branch_name,
    )


def current_bank_names(db: Session, employee_ids: list[int]) -> dict[int, str]:
    """Bank name of each employee's live primary account."""
    names: dict[int, str] = {}
    if not employee_ids:
        return names
    rows = (
        db.query(EmployeeBankAccount.employee_id, EmployeeBankAccount.bank_name)
        .filter(EmployeeBankAccount.employee_id.in_(employee_ids), EmployeeBankAccount.is_active.is_(True))
        .order_by(EmployeeBankAccount.id)
    )
    for employee_id, bank_name in rows:
        names[employee_id] = bank_name  # the newest account wins
    return names


def summary(r: BankChangeRequest, *, for_hr: bool = False, current_bank: Optional[str] = None) -> BankChangeSummary:
    data = dict(
        id=r.id, request_no=r.request_no, status=r.status, status_label=STATUS_LABELS.get(r.status, r.status),
        submitted_at=r.submitted_at, reviewed_at=r.reviewed_at, bank_name=r.new_bank_name,
        account_holder_name=r.new_account_holder_name, account_number_masked=mask_account(r.new_account_number),
        ifsc_code=r.new_ifsc_code, branch_name=r.new_branch_name, hr_remarks=r.hr_remarks,
    )
    if for_hr:
        employee = r.employee
        snapshot = r.old_bank_details_snapshot or {}
        data.update(
            employee_id=r.employee_id, employee_name=employee_full_name(employee),
            employee_code=employee.employee_code if employee else None,
            department=employee.department.name if employee and employee.department else None,
            current_bank_name=current_bank if r.status == BC_PENDING_HR else snapshot.get("bank_name"),
        )
    return BankChangeSummary(**data)


def employee_info(employee: Employee) -> BankChangeEmployeeInfo:
    return BankChangeEmployeeInfo(
        id=employee.id, code=employee.employee_code, name=employee_full_name(employee) or employee.employee_code,
        department=employee.department.name if employee.department else None,
        designation=employee.designation.name if employee.designation else None,
        work_email=employee.work_email, personal_email=employee.personal_email,
        mobile_number=employee.mobile_number,
        date_of_joining=employee.date_of_joining.isoformat() if employee.date_of_joining else None,
    )


def document_info(r: BankChangeRequest) -> BankChangeDocument:
    return BankChangeDocument(
        document_type=r.proof_document_type, document_type_label=DOC_LABELS.get(r.proof_document_type, ""),
        file_name=r.proof_document_name, content_type=r.proof_document_content_type, size=r.proof_document_size,
    )


def email_statuses(db: Session, r: BankChangeRequest) -> list[BankChangeEmailStatus]:
    rows = (
        db.query(EmailMessage)
        .filter(EmailMessage.related_type == EMAIL_RELATED_TYPE, EmailMessage.related_id == str(r.id))
        .order_by(EmailMessage.id)
    )
    return [
        BankChangeEmailStatus(id=m.id, category=m.category, status=m.status, attempts=m.attempts,
                              last_error=m.last_error, sent_at=m.sent_at)
        for m in rows
    ]


def detail(db: Session, r: BankChangeRequest, *, for_hr: bool, can_decide: bool = False) -> BankChangeDetail:
    employee = r.employee
    if r.status == BC_PENDING_HR:
        existing = masked_from_account(primary_account(db, r.employee_id))
    else:
        existing = masked_from_snapshot(r.old_bank_details_snapshot)
    reviewer = r.reviewer
    reviewer_name = None
    if reviewer is not None:
        reviewer_name = (employee_full_name(reviewer.employee) if reviewer.employee else None) or reviewer.username
    return BankChangeDetail(
        id=r.id, request_no=r.request_no, status=r.status, status_label=STATUS_LABELS.get(r.status, r.status),
        submitted_at=r.submitted_at, reviewed_at=r.reviewed_at, reviewed_by_name=reviewer_name,
        employee_remarks=r.employee_remarks, hr_remarks=r.hr_remarks,
        employee=employee_info(employee) if for_hr and employee else None,
        existing_bank=existing, new_bank=new_details(r), document=document_info(r), can_decide=can_decide,
        emails=email_statuses(db, r) if for_hr else [],
    )
