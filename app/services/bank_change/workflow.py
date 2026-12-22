"""The bank change workflow: submit, HR approve, HR reject.

Approval updates the employee's existing bank record (employee_bank_accounts)
and the request in the caller's single transaction; the caller commits, so
both succeed or fail together. Notifications and emails are guarded and can
never undo it.
"""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.crypto import encrypt_bytes
from app.models.bank_change import BC_APPROVED, BC_PENDING_HR, BC_REJECTED, DOC_LABELS, BankChangeRequest
from app.models.employee import Employee, EmployeeBankAccount
from app.models.user import AdminUser
from app.schemas.bank_change import BankChangeSubmit
from app.services import audit
from app.services.bank_change import notify
from app.services.bank_change.files import ProofFile
from app.services.bank_change.serialize import account_snapshot, mask_account, primary_account
from app.services.reporting import employee_full_name

BANK_AUDIT_EXCLUDE = ("id", "employee_id", "created_at", "updated_at")


class BankChangeError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _label(employee: Optional[Employee], fallback) -> str:
    return employee.employee_code if employee else str(fallback)


def pending_request(db: Session, employee_id: int) -> Optional[BankChangeRequest]:
    return (
        db.query(BankChangeRequest)
        .filter(BankChangeRequest.employee_id == employee_id, BankChangeRequest.status == BC_PENDING_HR)
        .first()
    )


def submit(db: Session, employee: Employee, user: AdminUser, data: BankChangeSubmit, proof: ProofFile) -> BankChangeRequest:
    if (employee.status or "").strip().lower() != "active":
        raise BankChangeError("Only an active employee can request a bank account change.", 409)
    existing = pending_request(db, employee.id)
    if existing is not None:
        raise BankChangeError(
            f"You already have a bank change request awaiting HR approval ({existing.request_no}).", 409)

    current = primary_account(db, employee.id)
    if current is not None and current.account_number == data.account_number \
            and (current.ifsc_code or "").upper() == data.ifsc_code:
        raise BankChangeError("These bank details are the same as your current bank account.", 422)

    now = _now()
    r = BankChangeRequest(
        request_no=f"TMP-{employee.id}-{now.timestamp()}", employee_id=employee.id,
        bank_account_id=current.id if current else None, status=BC_PENDING_HR,
        old_bank_details_snapshot=account_snapshot(current),
        new_account_holder_name=data.account_holder_name, new_bank_name=data.bank_name,
        new_account_number=data.account_number, new_ifsc_code=data.ifsc_code, new_branch_name=data.branch_name,
        proof_document_type=data.document_type, proof_document_name=proof.name,
        proof_document_content_type=proof.content_type, proof_document_size=len(proof.data),
        proof_document_data=encrypt_bytes(proof.data), employee_remarks=data.employee_remarks, submitted_at=now,
    )
    r.employee = employee
    try:
        with db.begin_nested():
            db.add(r)
            db.flush()
    except IntegrityError:
        raise BankChangeError("You already have a bank change request awaiting HR approval.", 409) from None
    r.request_no = f"BCR-{now.year}-{r.id:05d}"
    audit.record(
        db, user, "bank_change.submit", entity_type="bank_change_request", entity_id=r.id, employee_id=employee.id,
        summary=(f"Submitted bank change request {r.request_no} to {data.bank_name} "
                 f"({mask_account(data.account_number)}, {DOC_LABELS[data.document_type]})"),
    )
    db.flush()
    notify.submitted(db, r, user)
    return r


def _check_reviewable(r: BankChangeRequest, user: AdminUser, verb: str) -> None:
    if r.status != BC_PENDING_HR:
        raise BankChangeError("This request has already been reviewed.", 409)
    if user.employee_id is not None and user.employee_id == r.employee_id:
        raise BankChangeError(f"You cannot {verb} your own bank change request.", 403)


def _target_account(db: Session, r: BankChangeRequest, employee: Employee) -> Optional[EmployeeBankAccount]:
    if r.bank_account_id is not None:
        recorded = db.get(EmployeeBankAccount, r.bank_account_id)
        if recorded is not None and recorded.employee_id != employee.id:
            raise BankChangeError("The bank account on this request does not belong to the employee.", 409)
    return primary_account(db, employee.id)


def approve(db: Session, r: BankChangeRequest, user: AdminUser, remarks: Optional[str]) -> BankChangeRequest:
    _check_reviewable(r, user, "approve")
    employee = db.get(Employee, r.employee_id)
    if employee is None:
        raise BankChangeError("The employee record for this request no longer exists.", 404)

    account = _target_account(db, r, employee)
    before = audit.snapshot(account, exclude=BANK_AUDIT_EXCLUDE) if account else {}
    r.old_bank_details_snapshot = account_snapshot(account)
    if account is None:
        account = EmployeeBankAccount(employee_id=employee.id, is_primary=True, is_active=True)
        db.add(account)
    account.account_holder_name = r.new_account_holder_name
    account.bank_name = r.new_bank_name
    account.account_number = r.new_account_number
    account.ifsc_code = r.new_ifsc_code
    account.branch_name = r.new_branch_name
    db.flush()

    now = _now()
    r.bank_account_id = account.id
    r.status = BC_APPROVED
    r.reviewed_by = user.id
    r.reviewed_at = now
    r.hr_remarks = remarks
    diff = audit.changes(before, audit.snapshot(account, exclude=BANK_AUDIT_EXCLUDE))
    audit.record(
        db, user, "bank_change.approve", entity_type="bank_change_request", entity_id=r.id, employee_id=employee.id,
        details={"changes": diff, **({"remarks": remarks} if remarks else {})},
        summary=(f"Approved bank change request {r.request_no} of {employee_full_name(employee) or employee.employee_code}"
                 f": bank account now {r.new_bank_name} ({mask_account(r.new_account_number)})"),
    )
    db.flush()
    notify.approved(db, r)
    return r


def reject(db: Session, r: BankChangeRequest, user: AdminUser, remarks: str) -> BankChangeRequest:
    _check_reviewable(r, user, "reject")
    if not (remarks or "").strip():
        raise BankChangeError("A rejection reason is required.", 422)
    r.status = BC_REJECTED
    r.reviewed_by = user.id
    r.reviewed_at = _now()
    r.hr_remarks = remarks.strip()
    audit.record(
        db, user, "bank_change.reject", entity_type="bank_change_request", entity_id=r.id, employee_id=r.employee_id,
        details={"remarks": r.hr_remarks},
        summary=f"Rejected bank change request {r.request_no} of employee {_label(r.employee, r.employee_id)}",
    )
    db.flush()
    notify.rejected(db, r)
    return r
