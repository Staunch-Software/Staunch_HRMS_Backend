import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.control.support import SUPPORT_USERNAME
from app.core.db import get_db
from app.core.microsoft_auth import validate_microsoft_access_token
from app.core.security import (
    MAX_FAILED_LOGINS,
    PASSWORD_RULES,
    clear_lock,
    client_ip,
    get_current_user,
    hash_password,
    issue_token,
    lock_message,
    locked_minutes_left,
    login_block_reason,
    password_problem,
    register_failed_login,
    revoke_sessions,
    verify_password,
)
from app.models.user import ROLE_EMPLOYEE, AdminUser
from app.models.access_request import (
    METHOD_EMAIL_OTP,
    METHOD_MICROSOFT,
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_REVOKED,
    AccessRequest,
)
from app.services.access_requests import (
    employee_for_email,
    get_or_create_request,
    is_active_employee,
    login_user_for,
)
from app.services.email_otp import normalize_email, request_otp, verify_otp
from app.services import sign_in
from app.core.config import settings
from app.models.employee import Employee
from app.models.microsoft_guest_invitation import MicrosoftGuestInvitation
from app.schemas.auth import (
    ChangePasswordRequest,
    ChangePasswordResponse,
    CurrentUserResponse,
    GuestInvitationRequest,
    GuestInvitationResponse,
    EmailOtpRequest,
    EmailOtpRequestResponse,
    EmailOtpVerifyRequest,
    EmailOtpVerifyResponse,
    LoginRequest,
    MicrosoftTokenRequest,
    TokenResponse,
)
from app.services import audit
from app.services.employee_code import normalize_employee_code
from app.services.reporting import employee_full_name, has_direct_reports, has_team
from app.services.microsoft_guest_invitations import (
    is_valid_email,
    process_guest_invitation,
)
from app.services.microsoft_guest_rate_limit import (
    record_and_check_guest_invitation_attempt,
)

router = APIRouter(tags=["auth"])
logger = logging.getLogger(__name__)

def _microsoft_claims(db: Session, token: str) -> dict:
    """The validated Microsoft token claims for this customer's Microsoft app."""
    try:
        config = sign_in.require_microsoft(db)
    except sign_in.SignInUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    return validate_microsoft_access_token(token, config)


def _require_email_code(db: Session) -> None:
    if not sign_in.email_code_enabled(db):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Email code sign-in is not available for this company.")


@router.get("/auth/sign-in-options")
def sign_in_options(db: Session = Depends(get_db)):
    """What the login page offers for this company. Password sign-in is always available."""
    return sign_in.public_options(db)


GUEST_INVITATION_MESSAGE = (
    "If the account is eligible, Microsoft invitation instructions "
    "will be sent to the registered email."
)


def _find_login_user(db: Session, username: str) -> Optional[AdminUser]:
    """Exact username first; employee logins (username = employee code) also
    match case-insensitively and in any code spelling ("stemp5", "ST-EMP-05")."""
    username = (username or "").strip()
    user = db.query(AdminUser).filter(AdminUser.username == username).first()
    if user is not None:
        return user
    candidates = {username.upper(), normalize_employee_code(username)} - {""}
    if not candidates:
        return None
    return (
        db.query(AdminUser)
        .filter(AdminUser.username.in_(candidates), AdminUser.role == ROLE_EMPLOYEE)
        .first()
    )


INVALID_LOGIN = "Invalid username or password"
LOCKED_STATUS = status.HTTP_423_LOCKED


@router.post("/auth/login", response_model=TokenResponse)
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)):
    user = _find_login_user(db, payload.username)
    if user is None or user.username == SUPPORT_USERNAME:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_LOGIN)
    ip = client_ip(request)
    minutes = locked_minutes_left(user)
    if minutes:
        raise HTTPException(status_code=LOCKED_STATUS, detail=lock_message(minutes))
    if not verify_password(payload.password, user.hashed_password):
        if not user.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_LOGIN)
        attempt = (user.failed_login_count or 0) + 1
        locked = register_failed_login(user)
        audit.record(db, user, "auth.login_failed", entity_type="user", entity_id=user.id,
                     employee_id=user.employee_id, ip_address=ip,
                     summary=f"Failed sign-in for {user.username} (attempt {attempt} of {MAX_FAILED_LOGINS})")
        if locked:
            audit.record(db, user, "auth.lockout", entity_type="user", entity_id=user.id,
                         employee_id=user.employee_id, ip_address=ip,
                         summary=f"Login {user.username} locked after {MAX_FAILED_LOGINS} failed attempts")
        db.commit()
        if locked:
            raise HTTPException(status_code=LOCKED_STATUS, detail=lock_message(locked_minutes_left(user)))
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_LOGIN)
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_LOGIN)
    reason = login_block_reason(user)
    if reason:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason)
    clear_lock(user)
    user.last_login_at = datetime.now(timezone.utc)
    audit.record(db, user, "auth.login", entity_type="user", entity_id=user.id, employee_id=user.employee_id,
                 ip_address=ip, summary=f"{user.username} signed in")
    db.commit()
    return TokenResponse(access_token=issue_token(user), role=user.role,
                         must_change_password=user.must_change_password)


@router.post("/auth/microsoft/link")
def link_microsoft_account(
    payload: MicrosoftTokenRequest,
    request: Request,
    current_user: AdminUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not current_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your HRMS account is inactive.",
        )

    if current_user.must_change_password:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please change your HRMS password before linking Microsoft.",
        )

    reason = login_block_reason(current_user)
    if reason:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=reason,
        )

    claims = _microsoft_claims(db, payload.microsoft_access_token)

    tenant_id = claims["tid"]
    object_id = claims["oid"]

    existing_user = (
        db.query(AdminUser)
        .filter(
            AdminUser.microsoft_tenant_id == tenant_id,
            AdminUser.microsoft_object_id == object_id,
        )
        .first()
    )

    if existing_user and existing_user.id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This Microsoft account is already linked to another HRMS account.",
        )

    if current_user.microsoft_tenant_id or current_user.microsoft_object_id:
        if (
            current_user.microsoft_tenant_id == tenant_id
            and current_user.microsoft_object_id == object_id
        ):
            return {
                "success": True,
                "message": "This Microsoft account is already linked.",
            }

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A different Microsoft account is already linked. Contact HR.",
        )

    current_user.microsoft_tenant_id = tenant_id
    current_user.microsoft_object_id = object_id

    audit.record(
        db,
        current_user,
        "auth.microsoft_link",
        entity_type="user",
        entity_id=current_user.id,
        employee_id=current_user.employee_id,
        ip_address=client_ip(request),
        summary=f"{current_user.username} linked a Microsoft account",
    )

    db.commit()

    return {
        "success": True,
        "message": "Microsoft account linked successfully.",
    }


ACCESS_MESSAGES = {
    STATUS_PENDING: ("ACCESS_PENDING", "Your access request is pending administrator approval."),
    STATUS_REJECTED: ("ACCESS_REJECTED", "Your access request was not approved. Please contact HR."),
    STATUS_REVOKED: ("ACCESS_REVOKED", "Your access has been revoked. Please contact HR."),
}


def _access_denied(access_status: str, reason: Optional[str] = None) -> HTTPException:
    code, message = ACCESS_MESSAGES[access_status]
    detail = {"code": code, "message": message}
    if reason and access_status != STATUS_PENDING:
        detail["reason"] = reason
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def _microsoft_email(claims: dict) -> str:
    for key in ("preferred_username", "email", "upn"):
        value = claims.get(key)
        if isinstance(value, str) and "@" in value:
            return value.strip().lower()
    return ""


def _approved_microsoft_user(db: Session, claims: dict) -> Optional[AdminUser]:
    """Company Microsoft account not yet linked to a login: HR must approve it
    first. Returns the employee's login once approved (and links the identity);
    raises the matching 403 otherwise; None when this is not a company account."""
    email = _microsoft_email(claims)
    if not email or not sign_in.is_company_email(db, email):
        return None

    tenant_id, object_id = claims["tid"], claims["oid"]
    employee = employee_for_email(db, email, work=True)
    if employee is not None and not is_active_employee(employee):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EMPLOYEE_INACTIVE", "message": "Your employee record is inactive. Contact HR."},
        )

    access = get_or_create_request(db, email, METHOD_MICROSOFT, employee, tenant_id, object_id)
    if access.status == STATUS_PENDING:
        access.microsoft_tenant_id, access.microsoft_object_id = tenant_id, object_id
    db.commit()

    if access.status != STATUS_APPROVED:
        raise _access_denied(access.status, access.decision_reason)
    if (access.microsoft_object_id or object_id) != object_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This Microsoft identity does not match the approved request. Please contact HR.",
        )

    user = login_user_for(db, access)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your HRMS account is inactive or unavailable. Please contact HR.",
        )
    if (user.microsoft_tenant_id or tenant_id) != tenant_id or (user.microsoft_object_id or object_id) != object_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A different Microsoft identity is already linked to this HRMS account.",
        )
    user.microsoft_tenant_id, user.microsoft_object_id = tenant_id, object_id
    return user


@router.post("/auth/microsoft/login", response_model=TokenResponse)
def microsoft_login(
    payload: MicrosoftTokenRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    claims = _microsoft_claims(db, payload.microsoft_access_token)

    user = (
        db.query(AdminUser)
        .filter(
            AdminUser.microsoft_tenant_id == claims["tid"],
            AdminUser.microsoft_object_id == claims["oid"],
        )
        .first()
    )

    if user is None:
        user = _approved_microsoft_user(db, claims)
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your Microsoft account is not linked to an HRMS account. Please sign in with your HRMS credentials first.",
            )
    else:
        revoked = (
            db.query(AccessRequest.id)
            .filter(
                AccessRequest.microsoft_tenant_id == claims["tid"],
                AccessRequest.microsoft_object_id == claims["oid"],
                AccessRequest.status.in_([STATUS_REJECTED, STATUS_REVOKED]),
            )
            .first()
        )
        if revoked:
            raise _access_denied(STATUS_REVOKED)

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your HRMS account is inactive.",
        )

    reason = login_block_reason(user)
    if reason:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=reason,
        )

    user.last_login_at = datetime.now(timezone.utc)

    audit.record(
        db,
        user,
        "auth.microsoft_login",
        entity_type="user",
        entity_id=user.id,
        employee_id=user.employee_id,
        ip_address=client_ip(request),
        summary=f"{user.username} signed in using Microsoft",
    )

    db.commit()

    return TokenResponse(
        access_token=issue_token(user, auth_method="microsoft"),
        role=user.role,
        must_change_password=user.must_change_password,
    )


@router.post("/auth/microsoft/guest-login", response_model=TokenResponse)
def microsoft_guest_login(
    payload: MicrosoftTokenRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    # Validate the Microsoft access token.
    claims = _microsoft_claims(db, payload.microsoft_access_token)

    tenant_id = claims["tid"]
    guest_object_id = claims["oid"]

    # Find the invitation created for this exact Microsoft guest.
    invitation = (
        db.query(MicrosoftGuestInvitation)
        .filter(
            MicrosoftGuestInvitation.guest_object_id == guest_object_id,
            MicrosoftGuestInvitation.status.in_(
                ["PendingAcceptance", "Completed"]
            ),
        )
        .first()
    )

    if invitation is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No valid HRMS guest invitation was found. Please contact HR.",
        )

    # Verify that the employee still exists and the invitation
    # still matches the employee's registered personal email.
    employee = (
        db.query(Employee)
        .filter(Employee.id == invitation.employee_id)
        .first()
    )

    if (
        employee is None
        or (employee.status or "").strip().lower() != "active"
        or (employee.personal_email or "").strip().lower()
        != invitation.email.strip().lower()
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your employee account is not eligible for guest sign-in. Please contact HR.",
        )

    # Find the existing HRMS employee login.
    user = (
        db.query(AdminUser)
        .filter(
            AdminUser.id == invitation.admin_user_id,
            AdminUser.employee_id == employee.id,
            AdminUser.role == ROLE_EMPLOYEE,
        )
        .first()
    )

    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your HRMS account is inactive or unavailable. Please contact HR.",
        )

    reason = login_block_reason(user)
    if reason:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=reason,
        )

    # Do not allow an identity already linked to another HRMS account.
    identity_owner = (
        db.query(AdminUser)
        .filter(
            AdminUser.microsoft_tenant_id == tenant_id,
            AdminUser.microsoft_object_id == guest_object_id,
            AdminUser.id != user.id,
        )
        .first()
    )

    if identity_owner is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This Microsoft identity is already linked to another HRMS account.",
        )

    # Do not overwrite a different Microsoft identity already linked
    # to this employee's HRMS account.
    if (
        user.microsoft_tenant_id
        and user.microsoft_tenant_id != tenant_id
    ) or (
        user.microsoft_object_id
        and user.microsoft_object_id != guest_object_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A different Microsoft identity is already linked to this HRMS account.",
        )

    # Link the verified guest identity to the existing HRMS account.
    user.microsoft_tenant_id = tenant_id
    user.microsoft_object_id = guest_object_id
    user.last_login_at = datetime.now(timezone.utc)

    # Mark the invitation as completed after successful verification.
    if invitation.status != "Completed":
        invitation.status = "Completed"
        invitation.completed_at = datetime.now(timezone.utc)

    audit.record(
        db,
        user,
        "auth.microsoft_guest_login",
        entity_type="user",
        entity_id=user.id,
        employee_id=user.employee_id,
        ip_address=client_ip(request),
        summary=f"{user.username} signed in using Microsoft guest authentication",
    )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This Microsoft identity is already linked to another HRMS account.",
        )

    # Microsoft guest authentication satisfies the initial
    # HRMS password-change requirement without changing the
    # stored must_change_password setting.
    return TokenResponse(
        access_token=issue_token(user, auth_method="microsoft_guest"),
        role=user.role,
        must_change_password=False,
    )


@router.get("/auth/password-rules")
def read_password_rules():
    return {"rules": list(PASSWORD_RULES)}



@router.get("/auth/me", response_model=CurrentUserResponse)
def read_current_user(
    current_user: AdminUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    employee = current_user.employee

    return CurrentUserResponse(
        id=current_user.id,
        username=current_user.username,
        is_active=current_user.is_active,
        role=current_user.role,
        employee_id=current_user.employee_id,
        employee_name=employee_full_name(employee),
        employee_code=employee.employee_code if employee else None,
        has_reports=bool(employee) and has_team(db, employee.id),
        has_direct_reports=bool(employee) and has_direct_reports(db, employee.id),
        must_change_password=current_user.must_change_password,
        auth_method=getattr(current_user, "_auth_method", "password"),
        last_login_at=current_user.last_login_at,
        support=getattr(current_user, "support_session", None),
    )



@router.post("/auth/change-password", response_model=ChangePasswordResponse)
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    current_user: AdminUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(payload.current_password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
    new_password = payload.new_password
    problem = password_problem(new_password, current_user.username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    if new_password == payload.current_password:
        raise HTTPException(status_code=400, detail="New password must be different from the current password.")
    current_user.hashed_password = hash_password(new_password)
    current_user.must_change_password = False
    current_user.password_changed_at = datetime.now(timezone.utc)
    revoke_sessions(current_user)
    audit.record(db, current_user, "auth.password_change", entity_type="user", entity_id=current_user.id,
                 employee_id=current_user.employee_id, ip_address=client_ip(request),
                 summary=f"{current_user.username} changed their password")
    db.commit()
    return ChangePasswordResponse(access_token=issue_token(current_user))


@router.post(
    "/auth/microsoft/guest-invitation",
    response_model=GuestInvitationResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def request_microsoft_guest_invitation(
    payload: GuestInvitationRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Request a Microsoft B2B guest invitation for an eligible employee.

    The response is always the same generic message, so it never reveals
    whether the email belongs to an employee. See
    app/services/microsoft_guest_invitations.py for the workflow.
    """
    if not sign_in.guest_accounts_enabled(db):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Personal email sign-in with Microsoft is not available for this company.")
    email = (payload.email or "").strip().lower()

    try:
        # Persistent rate limits first; this commits before any row is locked.
        allowed = record_and_check_guest_invitation_attempt(
            db=db,
            email=email,
            ip_address=client_ip(request),
        )
        if allowed and is_valid_email(email):
            process_guest_invitation(db, email)
    except (SQLAlchemyError, RuntimeError) as exc:
        db.rollback()
        # Type only: SQLAlchemy error text includes bound values such as the email.
        logger.error(
            "Microsoft guest invitation request could not be processed: %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Personal email sign-in is temporarily unavailable. Please try again later.",
        )

    return GuestInvitationResponse(message=GUEST_INVITATION_MESSAGE)


OTP_REQUEST_MESSAGE = "If this email can be used to sign in, a 6-digit code has been sent to it."
OTP_INVALID_MESSAGE = "The code is invalid or has expired. Please check it or request a new code."


@router.post("/auth/email-otp/request", response_model=EmailOtpRequestResponse)
def request_email_otp(payload: EmailOtpRequest, request: Request, db: Session = Depends(get_db)):
    """Emails a sign-in code. The answer never depends on the address, so it
    cannot be used to find out who is registered."""
    _require_email_code(db)
    try:
        request_otp(db, payload.email, client_ip(request))
    except (SQLAlchemyError, RuntimeError) as exc:
        db.rollback()
        logger.error("Email OTP request could not be processed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email sign-in is temporarily unavailable. Please try again later.",
        )
    return EmailOtpRequestResponse(
        message=OTP_REQUEST_MESSAGE, resend_after_seconds=settings.EMAIL_OTP_RESEND_SECONDS
    )


@router.post("/auth/email-otp/verify", response_model=EmailOtpVerifyResponse)
def verify_email_otp(payload: EmailOtpVerifyRequest, request: Request, db: Session = Depends(get_db)):
    """A correct code proves email ownership only. Access is granted when HR
    has approved this email; otherwise an access request is (or stays) open."""
    _require_email_code(db)
    email = normalize_email(payload.email)
    if not verify_otp(db, email, payload.otp):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=OTP_INVALID_MESSAGE)

    ip = client_ip(request)
    employee = employee_for_email(db, email, work=False)
    access = get_or_create_request(db, email, METHOD_EMAIL_OTP, employee)
    db.commit()

    if access.status != STATUS_APPROVED:
        _, message = ACCESS_MESSAGES[access.status]
        if access.status != STATUS_PENDING and access.decision_reason:
            message = f"{message} Reason: {access.decision_reason}"
        return EmailOtpVerifyResponse(status=access.status.lower(), message=message)

    user = login_user_for(db, access)
    if user is not None and user.role != ROLE_EMPLOYEE:
        return EmailOtpVerifyResponse(
            status=STATUS_REVOKED.lower(),
            message="HR accounts cannot sign in with an email code. Use your password or Microsoft.",
        )
    if user is None or not user.is_active or login_block_reason(user):
        return EmailOtpVerifyResponse(
            status=STATUS_REVOKED.lower(),
            message="Your HRMS account is inactive or unavailable. Please contact HR.",
        )

    user.last_login_at = datetime.now(timezone.utc)
    audit.record(db, user, "auth.email_otp_login", entity_type="user", entity_id=user.id,
                 employee_id=user.employee_id, ip_address=ip,
                 summary=f"{user.username} signed in using Email OTP")
    db.commit()
    # Approved Email OTP sign-in satisfies the first-login password change, like Microsoft sign-in.
    return EmailOtpVerifyResponse(
        status=STATUS_APPROVED.lower(),
        message="Access approved.",
        access_token=issue_token(user, auth_method="email_otp"),
        role=user.role,
    )
