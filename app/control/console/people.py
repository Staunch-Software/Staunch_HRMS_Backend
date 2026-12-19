"""Console: support access to customer sites, and the console's own
staff logins (Owner only)."""
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control import support
from app.control.console import security as sec
from app.control.console.auth import ProviderUserRead
from app.control.models import ProviderUser, SupportGrant
from app.core.security import generate_temporary_password, hash_password
from app.core.tenancy import TenancyError

router = APIRouter(tags=["console-people"])

support_roles = sec.require_role(sec.ROLE_OWNER, sec.ROLE_SUPPORT)


# --- support access ------------------------------------------------------------

class GrantCreate(BaseModel):
    tenant_slug: str
    reason: str = Field(max_length=1000)
    hours: float = 1
    allow_changes: bool = False


class GrantRead(BaseModel):
    id: int
    staff_username: str
    staff_name: str
    tenant_slug: str
    reason: str
    allow_changes: bool
    starts_at: datetime
    expires_at: datetime
    revoked_at: Optional[datetime] = None
    revoked_by: Optional[str] = None
    active: bool


class GrantOpen(BaseModel):
    url: str
    expires_at: datetime


def _grant(g: SupportGrant) -> GrantRead:
    return GrantRead(id=g.id, staff_username=g.staff_username, staff_name=g.staff_name, tenant_slug=g.tenant_slug,
                     reason=g.reason, allow_changes=g.allow_changes, starts_at=g.starts_at, expires_at=g.expires_at,
                     revoked_at=g.revoked_at, revoked_by=g.revoked_by, active=support.is_active(g))


@router.get("/support-access", response_model=list[GrantRead])
def list_grants(slug: Optional[str] = None, user: ProviderUser = Depends(sec.any_role),
                session: Session = Depends(sec.get_session)):
    query = select(SupportGrant).order_by(SupportGrant.id.desc()).limit(100)
    if slug:
        query = query.where(SupportGrant.tenant_slug == slug)
    return [_grant(g) for g in session.scalars(query)]


@router.post("/support-access", response_model=GrantRead, status_code=201)
def create_grant(payload: GrantCreate, request: Request, user: ProviderUser = Depends(support_roles),
                 session: Session = Depends(sec.get_session)):
    if payload.allow_changes and user.role != sec.ROLE_OWNER:
        raise HTTPException(status_code=403, detail="Only an Owner can allow changes on a customer site.")
    try:
        grant = support.create_grant(session, staff_username=user.username, staff_name=user.display_name,
                                     tenant_slug=payload.tenant_slug, reason=payload.reason, hours=payload.hours,
                                     allow_changes=payload.allow_changes)
    except TenancyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    sec.record(session, user.username, "support.grant",
               f"Support access to {grant.tenant_slug} for {payload.hours:g} h, "
               f"{'changes allowed' if grant.allow_changes else 'read-only'}: {grant.reason}",
               grant.tenant_slug, request)
    session.commit()
    return _grant(grant)


def _own_grant(session: Session, grant_id: int) -> SupportGrant:
    grant = session.get(SupportGrant, grant_id)
    if grant is None:
        raise HTTPException(status_code=404, detail="Support access not found.")
    return grant


@router.post("/support-access/{grant_id}/open", response_model=GrantOpen)
def open_grant(grant_id: int, request: Request, user: ProviderUser = Depends(support_roles),
               session: Session = Depends(sec.get_session)):
    """Only the staff member the access was given to can open it."""
    grant = _own_grant(session, grant_id)
    if grant.staff_username != user.username:
        raise HTTPException(status_code=403, detail="This support access belongs to someone else.")
    try:
        url, _ = support.open_grant(grant)
    except TenancyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    sec.record(session, user.username, "support.open", f"Opened {grant.tenant_slug} under support access "
               f"#{grant.id}", grant.tenant_slug, request)
    session.commit()
    return GrantOpen(url=url, expires_at=grant.expires_at)


@router.post("/support-access/{grant_id}/revoke", response_model=GrantRead)
def revoke_grant(grant_id: int, request: Request, user: ProviderUser = Depends(support_roles),
                 session: Session = Depends(sec.get_session)):
    grant = _own_grant(session, grant_id)
    if grant.staff_username != user.username and user.role != sec.ROLE_OWNER:
        raise HTTPException(status_code=403, detail="Only its holder or an Owner can end this access.")
    if grant.revoked_at is None:
        grant.revoked_at = datetime.now(timezone.utc)
        grant.revoked_by = user.username
        sec.record(session, user.username, "support.revoke", f"Ended support access #{grant.id} to "
                   f"{grant.tenant_slug}", grant.tenant_slug, request)
        session.commit()
    support.forget(grant.id)
    return _grant(grant)


# --- staff logins ------------------------------------------------------------------

class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=150)
    display_name: str = Field(min_length=2, max_length=150)
    role: str


class UserUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=2, max_length=150)
    role: Optional[str] = None
    is_active: Optional[bool] = None


class UserWithPassword(BaseModel):
    user: ProviderUserRead
    temporary_password: str


def _check_role(role: str) -> str:
    if role not in sec.ROLES:
        raise HTTPException(status_code=400, detail=f"Role must be one of: {', '.join(sec.ROLES)}.")
    return role


def _active_owners(session: Session) -> int:
    return len(session.scalars(select(ProviderUser.id).where(ProviderUser.role == sec.ROLE_OWNER,
                                                             ProviderUser.is_active.is_(True))).all())


def _target(session: Session, user_id: int) -> ProviderUser:
    target = session.get(ProviderUser, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Login not found.")
    return target


def temporary_password() -> str:
    return generate_temporary_password(14)


@router.get("/users", response_model=list[ProviderUserRead])
def list_users(_: ProviderUser = Depends(sec.owner_only), session: Session = Depends(sec.get_session)):
    return list(session.scalars(select(ProviderUser).order_by(ProviderUser.username)))


@router.post("/users", response_model=UserWithPassword, status_code=201)
def create_user(payload: UserCreate, request: Request, user: ProviderUser = Depends(sec.owner_only),
                session: Session = Depends(sec.get_session)):
    username = payload.username.strip().lower()
    if " " in username:
        raise HTTPException(status_code=400, detail="Usernames cannot contain spaces.")
    if session.scalar(select(ProviderUser.id).where(ProviderUser.username == username)) is not None:
        raise HTTPException(status_code=409, detail="That username is taken.")
    password = temporary_password()
    target = ProviderUser(username=username, display_name=payload.display_name.strip(),
                          role=_check_role(payload.role), hashed_password=hash_password(password),
                          must_change_password=True)
    session.add(target)
    sec.record(session, user.username, "user.create", f"Created console login {username} ({target.role})",
               request=request)
    session.commit()
    return UserWithPassword(user=ProviderUserRead.model_validate(target), temporary_password=password)


@router.put("/users/{user_id}", response_model=ProviderUserRead)
def update_user(user_id: int, payload: UserUpdate, request: Request, user: ProviderUser = Depends(sec.owner_only),
                session: Session = Depends(sec.get_session)):
    target = _target(session, user_id)
    losing_owner = target.role == sec.ROLE_OWNER and target.is_active and (
        (payload.role is not None and payload.role != sec.ROLE_OWNER) or payload.is_active is False)
    if losing_owner and target.id == user.id:
        raise HTTPException(status_code=400, detail="You cannot remove your own Owner access.")
    if losing_owner and _active_owners(session) <= 1:
        raise HTTPException(status_code=400, detail="Keep at least one active Owner.")
    notes = []
    if payload.display_name is not None and payload.display_name.strip() != target.display_name:
        target.display_name = payload.display_name.strip()
        notes.append("name")
    if payload.role is not None and payload.role != target.role:
        target.role = _check_role(payload.role)
        target.token_version = (target.token_version or 0) + 1
        notes.append(f"role {target.role}")
    if payload.is_active is not None and payload.is_active != target.is_active:
        target.is_active = payload.is_active
        target.token_version = (target.token_version or 0) + 1
        notes.append("enabled" if payload.is_active else "disabled")
    if notes:
        sec.record(session, user.username, "user.update", f"{target.username}: {', '.join(notes)}", request=request)
        session.commit()
    return target


@router.post("/users/{user_id}/reset-password", response_model=UserWithPassword)
def reset_password(user_id: int, request: Request, user: ProviderUser = Depends(sec.owner_only),
                   session: Session = Depends(sec.get_session)):
    target = _target(session, user_id)
    password = temporary_password()
    target.hashed_password = hash_password(password)
    target.must_change_password = True
    target.failed_login_count = 0
    target.locked_until = None
    target.token_version = (target.token_version or 0) + 1
    sec.record(session, user.username, "user.reset_password", f"Reset the password of {target.username}",
               request=request)
    session.commit()
    return UserWithPassword(user=ProviderUserRead.model_validate(target), temporary_password=password)


@router.post("/users/{user_id}/reset-2fa", response_model=ProviderUserRead)
def reset_two_factor(user_id: int, request: Request, user: ProviderUser = Depends(sec.owner_only),
                     session: Session = Depends(sec.get_session)):
    """For a lost phone: the user sets up a new authenticator at next sign-in."""
    target = _target(session, user_id)
    target.totp_enabled = False
    target.totp_secret_sealed = None
    target.totp_last_step = 0
    target.token_version = (target.token_version or 0) + 1
    sec.record(session, user.username, "user.reset_2fa", f"Reset two-factor of {target.username}",
               request=request)
    session.commit()
    return target
