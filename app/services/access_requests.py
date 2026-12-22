"""Access requests: who may sign in with Email OTP or an unlinked Microsoft
work account, and the HR decisions on them. See app/models/access_request.py."""
import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.access_request import (
    METHOD_EMAIL_OTP,
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_REVOKED,
    AccessRequest,
)
from app.models.employee import Employee
from app.models.user import ROLE_EMPLOYEE, AdminUser
from app.services import audit
from app.services.email import template
from app.services.email.outbox import queue
from app.services.email.settings import can_send, email_settings
from app.services.payroll_settings import payslip_settings
from app.services.reporting import employee_full_name

logger = logging.getLogger(__name__)



class AccessError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def is_active_employee(employee: Optional[Employee]) -> bool:
    return employee is not None and (employee.status or "").strip().lower() == "active"


def _employees_with_email(db: Session, column, email: str) -> list[Employee]:
    return db.query(Employee).filter(func.lower(func.trim(column)) == email).limit(2).all()


def employee_for_email(db: Session, email: str, work: bool) -> Optional[Employee]:
    """The one employee registered with this email; None when there is no
    match or the match is ambiguous (HR then picks the employee)."""
    rows = _employees_with_email(db, Employee.work_email if work else Employee.personal_email, email)
    return rows[0] if len(rows) == 1 else None


def get_or_create_request(db: Session, email: str, method: str, employee: Optional[Employee],
                          tenant_id: Optional[str] = None, object_id: Optional[str] = None) -> AccessRequest:
    """The request for this email and method; a new one starts PENDING."""
    now = datetime.now(timezone.utc)
    query = db.query(AccessRequest).filter(AccessRequest.email == email, AccessRequest.auth_method == method)
    request = query.first()
    if request is None:
        request = AccessRequest(
            email=email, auth_method=method, employee_id=employee.id if employee else None,
            microsoft_tenant_id=tenant_id, microsoft_object_id=object_id,
            status=STATUS_PENDING, requested_at=now, last_requested_at=now,
        )
        try:
            with db.begin_nested():
                db.add(request)
        except IntegrityError:
            request = query.first()
        else:
            audit.record(db, None, "access_request.create", entity_type="access_request", entity_id=request.id,
                         employee_id=request.employee_id,
                         summary=f"Access requested by {email} ({method})")
            return request
    request.last_requested_at = now
    if request.status == STATUS_PENDING and request.employee_id is None and employee is not None:
        request.employee_id = employee.id
    return request


def login_user_for(db: Session, request: AccessRequest) -> Optional[AdminUser]:
    if request.employee_id is None:
        return None
    return db.query(AdminUser).filter(AdminUser.employee_id == request.employee_id).first()


def has_approved_access(db: Session, user: AdminUser, method: str) -> bool:
    return db.query(AccessRequest.id).filter(
        AccessRequest.employee_id == user.employee_id,
        AccessRequest.auth_method == method,
        AccessRequest.status == STATUS_APPROVED,
    ).first() is not None


def product_name(db: Session) -> str:
    company = (payslip_settings(db).company_name or "").strip()
    return f"{company} HRMS" if company else "HRMS"


def _notify(db: Session, request: AccessRequest, subject: str, heading: str, paragraphs: list[str]) -> None:
    if not can_send(email_settings(db)):
        return
    html, text = template.render(db, heading, paragraphs, link="/login", link_label=f"Open {product_name(db)}")
    queue(db, request.email, subject, html, text, category="ACCESS_REQUEST", related_type="access_request",
          related_id=request.id, employee_id=request.employee_id)


def _stamp(request: AccessRequest, actor: AdminUser, status: str, reason: Optional[str]) -> None:
    request.status = status
    request.decided_at = datetime.now(timezone.utc)
    request.decided_by = actor.id
    request.decided_by_username = actor.username
    request.decision_reason = reason


def _provision_login(db: Session, employee: Employee, actor: AdminUser, ip: Optional[str]) -> AdminUser:
    """The portal login for an existing employee who has none, so approval can
    complete. It reuses the Employee Logins convention (username = employee
    code) and gets a random password nobody sees; HR can set one from
    Employee Logins. No employee record is created."""
    # Imported here: security imports the access-request models.
    from app.core.security import generate_temporary_password, hash_password
    from app.services.leave import workflow

    username = (employee.employee_code or "").strip()
    if not username:
        raise AccessError("This employee has no employee code, so a login cannot be created.", 409)
    if db.query(AdminUser.id).filter(AdminUser.username == username).first():
        raise AccessError(f"The username '{username}' is already used by another login.", 409)
    user = AdminUser(
        username=username, role=ROLE_EMPLOYEE, employee_id=employee.id, is_active=True,
        hashed_password=hash_password(generate_temporary_password()), must_change_password=True,
    )
    db.add(user)
    db.flush()
    workflow.reroute_for_manager(db, employee.id)
    audit.record(db, actor, "employee_login.create", entity_type="user", entity_id=username,
                 employee_id=employee.id, ip_address=ip,
                 summary=f"Created login {username} while approving access")
    return user


def approve(db: Session, request: AccessRequest, actor: AdminUser, employee_id: Optional[int] = None,
            ip: Optional[str] = None) -> None:
    if request.status == STATUS_APPROVED:
        raise AccessError("This request is already approved.", 409)
    target_id = employee_id if employee_id is not None else request.employee_id
    employee = db.get(Employee, target_id) if target_id is not None else None
    if employee is None:
        raise AccessError("Select the employee this email belongs to before approving.", 400)
    if not is_active_employee(employee):
        raise AccessError("This employee is not active.", 409)
    if actor.employee_id is not None and actor.employee_id == employee.id:
        raise AccessError("You cannot approve your own access.", 403)
    user = db.query(AdminUser).filter(AdminUser.employee_id == employee.id).first()
    if user is not None and request.auth_method == METHOD_EMAIL_OTP and user.role != ROLE_EMPLOYEE:
        raise AccessError("HR logins cannot use email codes; they sign in with a password or Microsoft.", 409)
    if user is None:
        user = _provision_login(db, employee, actor, ip)
    elif not user.is_active:
        raise AccessError("This employee's HRMS login is disabled. Enable it in Employee Logins first.", 409)

    request.employee_id = employee.id
    _stamp(request, actor, STATUS_APPROVED, None)
    name = employee_full_name(employee) or employee.employee_code
    audit.record(db, actor, "access_request.approve", entity_type="access_request", entity_id=request.id,
                 employee_id=employee.id, ip_address=ip,
                 summary=f"Approved {request.auth_method} access for {name} ({request.email})")
    how = ("Sign in with Microsoft" if request.auth_method != METHOD_EMAIL_OTP
           else "Continue with Email and enter the code we send you")
    product = product_name(db)
    _notify(db, request, f"Your {product} access was approved", "Access approved",
            [f"Hello {name}, HR has approved your access to {product}.", f"On the sign-in page, choose: {how}."])


def reject(db: Session, request: AccessRequest, actor: AdminUser, reason: str, ip: Optional[str] = None) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise AccessError("Enter a reason for rejecting this request.", 400)
    if request.status != STATUS_PENDING:
        raise AccessError("Only pending requests can be rejected. Use revoke for approved access.", 409)
    _stamp(request, actor, STATUS_REJECTED, reason)
    audit.record(db, actor, "access_request.reject", entity_type="access_request", entity_id=request.id,
                 employee_id=request.employee_id, ip_address=ip,
                 summary=f"Rejected {request.auth_method} access for {request.email}", details={"reason": reason})
    product = product_name(db)
    _notify(db, request, f"Your {product} access request was not approved", "Access request not approved",
            [f"HR could not approve your access request to {product}.", f"Reason: {reason}",
             "Please contact HR if you think this is a mistake."])


def revoke(db: Session, request: AccessRequest, actor: AdminUser, reason: str, ip: Optional[str] = None) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise AccessError("Enter a reason for revoking this access.", 400)
    if request.status != STATUS_APPROVED:
        raise AccessError("Only approved access can be revoked.", 409)
    _stamp(request, actor, STATUS_REVOKED, reason)
    audit.record(db, actor, "access_request.revoke", entity_type="access_request", entity_id=request.id,
                 employee_id=request.employee_id, ip_address=ip,
                 summary=f"Revoked {request.auth_method} access for {request.email}", details={"reason": reason})
