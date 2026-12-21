"""Bank account change - employee self-service: the current bank details
(masked), a new change request with its proof document, and the employee's own
request history. Identity comes from the signed-in login, never the request."""
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.v1.me import get_current_employee
from app.core.crypto import decrypt_bytes
from app.core.db import get_db
from app.core.security import require_employee_user
from app.models.bank_change import BankChangeRequest
from app.models.employee import Employee
from app.models.user import AdminUser
from app.schemas.bank_change import BankChangeDetail, BankChangeSubmit, BankChangeSummary, MyBankDetails
from app.services import audit
from app.services.bank_change import serialize
from app.services.bank_change import workflow as flow
from app.services.bank_change.files import UploadError, read_proof
from app.services.bank_change.workflow import BankChangeError

router = APIRouter(prefix="/me", tags=["bank change (self-service)"], dependencies=[Depends(require_employee_user)])

FIELD_LABELS = {
    "account_holder_name": "Account holder name",
    "bank_name": "Bank name",
    "account_number": "Account number",
    "confirm_account_number": "Confirm account number",
    "ifsc_code": "IFSC code",
    "branch_name": "Branch name",
    "document_type": "Document type",
}


def _problem(loc: str, msg: str) -> dict:
    return {"loc": ["body", loc], "msg": msg}


def _validation_errors(error: ValidationError) -> list[dict]:
    problems = []
    for item in error.errors():
        field = str(item["loc"][0]) if item["loc"] else "form"
        msg = item["msg"].removeprefix("Value error, ")
        if not item["msg"].startswith("Value error"):
            msg = f"{FIELD_LABELS.get(field, field)}: {msg}"
        problems.append(_problem(field, msg))
    return problems


def document_response(r: BankChangeRequest) -> Response:
    data = decrypt_bytes(r.proof_document_data or b"")
    if not data:
        raise HTTPException(status_code=404, detail="Document not found.")
    return Response(
        content=data, media_type=r.proof_document_content_type,
        headers={"Content-Disposition": f'inline; filename="{r.proof_document_name}"', "Cache-Control": "no-store",
                 "X-Content-Type-Options": "nosniff"},
    )


def run(db: Session, action):
    """One workflow step in one transaction: commit, or roll back on error."""
    try:
        result = action()
        db.commit()
        return result
    except BankChangeError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="This request conflicts with an existing one.") from None
    except Exception:
        db.rollback()
        raise


def _own(db: Session, user: AdminUser, request_id: int) -> BankChangeRequest:
    r = db.get(BankChangeRequest, request_id)
    if r is None or r.employee_id != user.employee_id:
        raise HTTPException(status_code=404, detail="Bank change request not found.")
    return r


@router.get("/bank-details", response_model=MyBankDetails)
def my_bank_details(employee: Employee = Depends(get_current_employee), db: Session = Depends(get_db)):
    account = serialize.primary_account(db, employee.id)
    pending = flow.pending_request(db, employee.id)
    return MyBankDetails(
        has_bank_account=account is not None, bank_account=serialize.masked_from_account(account),
        pending_request_id=pending.id if pending else None, pending_request_no=pending.request_no if pending else None,
    )


@router.get("/bank-change-requests", response_model=list[BankChangeSummary])
def my_requests(employee: Employee = Depends(get_current_employee), db: Session = Depends(get_db)):
    rows = (db.query(BankChangeRequest).filter(BankChangeRequest.employee_id == employee.id)
            .order_by(BankChangeRequest.id.desc()).all())
    return [serialize.summary(r) for r in rows]


@router.post("/bank-change-requests", response_model=BankChangeDetail, status_code=status.HTTP_201_CREATED)
async def submit_request(
    account_holder_name: str = Form(""), bank_name: str = Form(""), account_number: str = Form(""),
    confirm_account_number: str = Form(""), ifsc_code: str = Form(""), branch_name: str = Form(""),
    document_type: str = Form(""), employee_remarks: Optional[str] = Form(None),
    document: Optional[UploadFile] = File(None),
    employee: Employee = Depends(get_current_employee), user: AdminUser = Depends(require_employee_user),
    db: Session = Depends(get_db),
):
    values = {
        "account_holder_name": account_holder_name, "bank_name": bank_name, "account_number": account_number,
        "confirm_account_number": confirm_account_number, "ifsc_code": ifsc_code, "branch_name": branch_name,
        "document_type": document_type, "employee_remarks": employee_remarks,
    }
    problems = [_problem(key, f"{label} is required.") for key, label in FIELD_LABELS.items()
                if not (values[key] or "").strip()]
    data = None
    if not problems:
        try:
            data = BankChangeSubmit(**values)
        except ValidationError as exc:
            problems = _validation_errors(exc)
    proof = None
    try:
        proof = await read_proof(document)
    except UploadError as exc:
        problems.append(_problem("document", str(exc)))
    if problems:
        raise HTTPException(status_code=422, detail=problems)

    r = run(db, lambda: flow.submit(db, employee, user, data, proof))
    return serialize.detail(db, r, for_hr=False)


@router.get("/bank-change-requests/{request_id}", response_model=BankChangeDetail)
def my_request(request_id: int, user: AdminUser = Depends(require_employee_user), db: Session = Depends(get_db)):
    return serialize.detail(db, _own(db, user, request_id), for_hr=False)


@router.get("/bank-change-requests/{request_id}/document")
def my_request_document(request_id: int, user: AdminUser = Depends(require_employee_user),
                        db: Session = Depends(get_db)):
    return document_response(_own(db, user, request_id))
