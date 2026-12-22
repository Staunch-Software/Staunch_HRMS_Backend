from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.control.support import SUPPORT_USERNAME
from app.core.db import get_db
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
from app.schemas.auth import (
    ChangePasswordRequest,
    ChangePasswordResponse,
    CurrentUserResponse,
    LoginRequest,
    TokenResponse,
)
from app.services import audit
from app.services.employee_code import normalize_employee_code
from app.services.reporting import employee_full_name, has_direct_reports, has_team

router = APIRouter(tags=["auth"])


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


@router.get("/auth/password-rules")
def read_password_rules():
    return {"rules": list(PASSWORD_RULES)}


@router.get("/auth/me", response_model=CurrentUserResponse)
def read_current_user(current_user: AdminUser = Depends(get_current_user), db: Session = Depends(get_db)):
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
