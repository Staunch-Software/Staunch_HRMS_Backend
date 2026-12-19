"""Console sign-in. Step 1: username and password. Step 2: the
authenticator code; on the very first sign-in the user first adds the
console to an authenticator app (enrol)."""
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.control.console import security as sec
from app.control.models import ProviderUser
from app.control.sealing import seal, unseal
from app.core.security import (
    clear_lock, hash_password, lock_message, locked_minutes_left, password_problem, register_failed_login,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["console-auth"])

INVALID = "Invalid username or password"


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginStep(BaseModel):
    stage: str  # "verify" | "enroll"
    challenge: str
    secret: Optional[str] = None
    otpauth_uri: Optional[str] = None


class CodeRequest(BaseModel):
    challenge: str
    code: str


class ProviderUserRead(BaseModel):
    id: int
    username: str
    display_name: str
    role: str
    is_active: bool
    must_change_password: bool
    totp_enabled: bool
    last_login_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class SessionRead(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: ProviderUserRead


class ChangePassword(BaseModel):
    current_password: str
    new_password: str


def _failed(session: Session, user: ProviderUser, request: Request, what: str) -> HTTPException:
    locked = register_failed_login(user)
    sec.record(session, user.username, "auth.failed", f"Failed {what} for {user.username}", request=request)
    session.commit()
    if locked:
        return HTTPException(status_code=status.HTTP_423_LOCKED, detail=lock_message(locked_minutes_left(user)))
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                         detail=INVALID if what == "password" else "Wrong or expired code.")


def _check_lock(user: ProviderUser) -> None:
    minutes = locked_minutes_left(user)
    if minutes:
        raise HTTPException(status_code=status.HTTP_423_LOCKED, detail=lock_message(minutes))


@router.post("/login", response_model=LoginStep)
def login(payload: LoginRequest, request: Request, session: Session = Depends(sec.get_session)):
    user = session.query(ProviderUser).filter(ProviderUser.username == payload.username.strip().lower()).first()
    if user is None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID)
    _check_lock(user)
    if not verify_password(payload.password, user.hashed_password):
        raise _failed(session, user, request, "password")
    if user.totp_enabled:
        return LoginStep(stage="verify", challenge=sec.issue_challenge(user, "verify"))
    if not user.totp_secret_sealed:
        user.totp_secret_sealed = seal(sec.new_totp_secret())
        session.commit()
    secret = unseal(user.totp_secret_sealed)
    return LoginStep(stage="enroll", challenge=sec.issue_challenge(user, "enroll"), secret=secret,
                     otpauth_uri=sec.otpauth_uri(user.username, secret))


def _finish(session: Session, user: ProviderUser, request: Request, enrolled: bool) -> SessionRead:
    clear_lock(user)
    user.last_login_at = datetime.now(timezone.utc)
    sec.record(session, user.username, "auth.enrolled" if enrolled else "auth.login",
               f"{user.username} {'set up two-factor and signed in' if enrolled else 'signed in'}", request=request)
    session.commit()
    return SessionRead(access_token=sec.issue_access_token(user), user=ProviderUserRead.model_validate(user))


@router.post("/verify", response_model=SessionRead)
def verify(payload: CodeRequest, request: Request, session: Session = Depends(sec.get_session)):
    user = sec.challenge_user(session, payload.challenge, "verify")
    _check_lock(user)
    if not sec.check_totp(user, payload.code):
        raise _failed(session, user, request, "code")
    return _finish(session, user, request, enrolled=False)


@router.post("/enroll", response_model=SessionRead)
def enroll(payload: CodeRequest, request: Request, session: Session = Depends(sec.get_session)):
    user = sec.challenge_user(session, payload.challenge, "enroll")
    _check_lock(user)
    if user.totp_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Two-factor is already set up.")
    if not sec.check_totp(user, payload.code):
        raise _failed(session, user, request, "code")
    user.totp_enabled = True
    return _finish(session, user, request, enrolled=True)


@router.get("/me", response_model=ProviderUserRead)
def me(user: ProviderUser = Depends(sec.current_provider_user)):
    return user


@router.post("/change-password", response_model=SessionRead)
def change_password(payload: ChangePassword, request: Request,
                    user: ProviderUser = Depends(sec.current_provider_user),
                    session: Session = Depends(sec.get_session)):
    user = session.merge(user)
    if not verify_password(payload.current_password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The current password is wrong.")
    problem = password_problem(payload.new_password, user.username)
    if problem is None and len(payload.new_password) < 12:
        problem = "Console passwords must be at least 12 characters."
    if problem:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=problem)
    if verify_password(payload.new_password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose a new password.")
    user.hashed_password = hash_password(payload.new_password)
    user.must_change_password = False
    user.token_version = (user.token_version or 0) + 1
    sec.record(session, user.username, "auth.password_changed", f"{user.username} changed their password",
               request=request)
    session.commit()
    return SessionRead(access_token=sec.issue_access_token(user), user=ProviderUserRead.model_validate(user))
