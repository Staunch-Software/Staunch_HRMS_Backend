import secrets
import string
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from app.core import tenancy
from app.core.config import settings
from app.core.db import get_db
from app.models.access_request import METHOD_EMAIL_OTP, STATUS_APPROVED, AccessRequest
from app.models.user import ROLE_EMPLOYEE, ROLE_HR, AdminUser

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_PREFIX}/auth/login")


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def create_access_token(
    subject: str, expires_delta: Optional[timedelta] = None, extra_claims: Optional[dict] = None
) -> str:
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode = {**(extra_claims or {}), "sub": subject, "exp": expire}
    if tenancy.is_multi_tenant():
        to_encode["tid"] = tenancy.require_tenant().slug
    return jwt.encode(to_encode, tenancy.jwt_signing_key(), algorithm=settings.JWT_ALGORITHM)


def _credentials_exception() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def decode_token_claims(token: str) -> dict:
    try:
        payload = jwt.decode(token, tenancy.jwt_signing_key(), algorithms=[settings.JWT_ALGORITHM])
    except (JWTError, tenancy.NoTenantError):
        raise _credentials_exception()
    if payload.get("sub") is None:
        raise _credentials_exception()
    if tenancy.is_multi_tenant() and payload.get("tid") != tenancy.require_tenant().slug:
        raise _credentials_exception()
    return payload


def decode_access_token(token: str) -> str:
    return decode_token_claims(token)["sub"]


# Sign-ins that never use the HRMS password, so its first-login change does not apply.
PASSWORDLESS_METHODS = ("microsoft", "microsoft_guest", "email_otp")


def issue_token(user: AdminUser, auth_method: str = "password") -> str:
    return create_access_token(subject=user.username,
                               extra_claims={"role": user.role, "tv": user.token_version or 0,
                                             "auth_method": auth_method})


def revoke_sessions(user: AdminUser) -> None:
    """Every token issued before this stops working at its next request."""
    user.token_version = (user.token_version or 0) + 1


# --- lockout -----------------------------------------------------------------

MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def locked_minutes_left(user: AdminUser, now: Optional[datetime] = None) -> int:
    """Whole minutes (rounded up) until a locked login opens again; 0 when not locked."""
    until = _aware(user.locked_until)
    now = now or datetime.now(timezone.utc)
    if until is None or until <= now:
        return 0
    return max(1, -(-int((until - now).total_seconds()) // 60))


def is_locked(user: AdminUser) -> bool:
    return locked_minutes_left(user) > 0


def lock_message(minutes: int) -> str:
    unit = "minute" if minutes == 1 else "minutes"
    return f"Too many failed attempts. Try again in {minutes} {unit} or ask HR to unlock."


def register_failed_login(user: AdminUser) -> bool:
    """Counts a wrong password; returns True when this attempt locked the login."""
    if user.locked_until is not None and not is_locked(user):
        user.locked_until = None
    user.failed_login_count = (user.failed_login_count or 0) + 1
    if user.failed_login_count >= MAX_FAILED_LOGINS:
        user.locked_until = datetime.now(timezone.utc) + timedelta(minutes=LOCKOUT_MINUTES)
        user.failed_login_count = 0
        return True
    return False


def clear_lock(user: AdminUser) -> None:
    user.failed_login_count = 0
    user.locked_until = None


# --- password rules ----------------------------------------------------------

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
COMMON_PASSWORDS = frozenset({
    "password", "password1", "password12", "password123", "passw0rd", "p@ssw0rd", "12345678", "123456789",
    "1234567890", "qwerty123", "qwerty12", "1q2w3e4r", "1qaz2wsx", "abc12345", "abcd1234", "admin123",
    "admin1234", "welcome1", "welcome123", "welcome@123", "letmein1", "iloveyou1", "india123", "india@123",
    "test1234", "test@123", "pass1234", "pass@123", "changeme1", "staunch123", "staunch@123", "hrms1234",
    "payroll123", "monkey123", "dragon123", "sunshine1", "football1", "baseball1", "trustno1", "master123",
})
PASSWORD_RULES = (
    f"At least {MIN_PASSWORD_LENGTH} characters",
    "At least one letter and one number",
    "Must not be or contain your username",
    "Must not be a common password",
)


def password_problem(password: str, username: Optional[str] = None) -> Optional[str]:
    """The first rule the password breaks, as a message for the user; None when it is acceptable."""
    password = password or ""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return "Password is too long."
    if not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
        return "Password must contain at least one letter and one number."
    name = (username or "").strip().lower()
    if name and name in password.lower():
        return "Password must not contain your username."
    if password.lower() in COMMON_PASSWORDS:
        return "This password is too common. Choose another."
    return None


TEMP_PASSWORD_ALPHABET = "".join(
    c for c in string.ascii_letters + string.digits if c not in "0O1lI"
)


def generate_temporary_password(length: int = 10) -> str:
    while True:
        password = "".join(secrets.choice(TEMP_PASSWORD_ALPHABET) for _ in range(length))
        if any(c.isdigit() for c in password) and any(c.isalpha() for c in password):
            return password


def login_block_reason(user: AdminUser) -> Optional[str]:
    """Why an otherwise valid login must be refused: an employee login whose
    employee record is gone or no longer Active. HR logins without an
    employee link are never blocked here."""
    if user.employee_id is None:
        return "This login is not linked to an employee. Contact HR." if user.role == ROLE_EMPLOYEE else None
    employee = user.employee
    if employee is None or (employee.status or "").strip().lower() != "active":
        return "Your employee record is inactive. Contact HR."
    return None


def _support_user(db: Session, claims: dict) -> AdminUser:
    """A Staunch support session (provider console). Valid only in multi
    mode, for the login staunch.support, while its grant is active."""
    from app.control import support

    if not tenancy.is_multi_tenant() or claims.get("sub") != support.SUPPORT_USERNAME:
        raise _credentials_exception()
    if not support.grant_is_valid(int(claims["sga"])):
        raise _credentials_exception()
    user = db.query(AdminUser).filter(AdminUser.username == support.SUPPORT_USERNAME).first()
    if user is None or int(claims.get("tv") or 0) != (user.token_version or 0):
        raise _credentials_exception()
    user.support_session = {"staff": claims.get("stf"), "read_only": bool(claims.get("ro", True)),
                            "expires_at": datetime.fromtimestamp(int(claims["exp"]), tz=timezone.utc)}
    return user


def user_from_token(db: Session, token: str, method: Optional[str] = None) -> AdminUser:
    """The login a session token belongs to; 401 when the token is invalid,
    revoked (token_version moved on), or the login is disabled or blocked.
    `method`: the HTTP method, so read-only support sessions can be refused
    anything that changes data."""
    claims = decode_token_claims(token)
    if claims.get("sga") is not None:
        user = _support_user(db, claims)
        if user.support_session["read_only"] and method and method.upper() not in ("GET", "HEAD", "OPTIONS"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="Staunch support access is read-only.")
        return user
    user = db.query(AdminUser).filter(AdminUser.username == claims["sub"]).first()
    if user is None or not user.is_active or login_block_reason(user):
        raise _credentials_exception()
    if int(claims.get("tv") or 0) != (user.token_version or 0):
        raise _credentials_exception()
    user._auth_method = claims.get("auth_method", "password")
    if user._auth_method == "email_otp":
        # An emailed code never opens an HR login, and revoking the approval ends existing sessions.
        approved = db.query(AccessRequest.id).filter(
            AccessRequest.employee_id == user.employee_id,
            AccessRequest.auth_method == METHOD_EMAIL_OTP,
            AccessRequest.status == STATUS_APPROVED,
        ).first()
        if user.role != ROLE_EMPLOYEE or approved is None:
            raise _credentials_exception()
    return user


def get_current_user(
    request: Request, token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)
) -> AdminUser:
    return user_from_token(db, token, request.method)


def client_ip(request) -> Optional[str]:
    client = getattr(request, "client", None)
    return client.host if client else None


def _require_password_current(user: AdminUser) -> None:
    if getattr(user, "_auth_method", "password") in PASSWORDLESS_METHODS:
        return
    if user.must_change_password:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Password change required")


def require_hr(user: AdminUser = Depends(get_current_user)) -> AdminUser:
    if user.role != ROLE_HR:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="HR access required")
    _require_password_current(user)
    return user


def require_employee_user(user: AdminUser = Depends(get_current_user)) -> AdminUser:
    """Any login linked to an employee record (EMPLOYEE role, or an HR user
    who is also an employee)."""
    if user.employee_id is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Employee access required")
    _require_password_current(user)
    return user
