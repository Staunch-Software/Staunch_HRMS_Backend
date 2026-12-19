"""Staunch support access to one customer's site.

A staff member asks for access with a reason, for at most
SUPPORT_ACCESS_MAX_HOURS. Opening the grant signs them in to the customer's
site as the login `staunch.support` (HR role, cannot sign in with a
password). The visit is written to the customer's Activity History. Access
is read-only unless an Owner allowed changes, and ends when the grant
expires or is revoked: every request checks the grant."""
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select

from app.control.db import control_session
from app.control.models import SupportGrant
from app.core import tenancy
from app.core.config import settings
from app.core.tenancy import TenancyError

SUPPORT_USERNAME = "staunch.support"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Grant lookups are cached briefly so a page load does not hit the control
# database on every request; revocation takes effect within this time.
CHECK_CACHE_SECONDS = 15

_checked: dict[tuple[int, str], tuple[float, bool]] = {}


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def is_active(grant: SupportGrant, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(timezone.utc)
    return grant.revoked_at is None and _aware(grant.starts_at) <= now < _aware(grant.expires_at)


def create_grant(session, *, staff_username: str, staff_name: str, tenant_slug: str, reason: str, hours: float,
                 allow_changes: bool) -> SupportGrant:
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise TenancyError("Give a reason of at least 10 characters; the customer can read it.")
    if not 0 < hours <= settings.SUPPORT_ACCESS_MAX_HOURS:
        raise TenancyError(f"Access can last at most {settings.SUPPORT_ACCESS_MAX_HOURS} hours.")
    tenant = tenancy.get_tenant(tenant_slug)
    if tenant.status != tenancy.STATUS_ACTIVE:
        raise TenancyError(f"Customer '{tenant_slug}' is {tenant.status}; support access needs an Active site.")
    now = datetime.now(timezone.utc)
    grant = SupportGrant(staff_username=staff_username, staff_name=staff_name, tenant_slug=tenant_slug,
                         reason=reason[:1000], allow_changes=allow_changes, starts_at=now,
                         expires_at=now + timedelta(hours=hours))
    session.add(grant)
    session.flush()
    return grant


def _ensure_support_login(db):
    from app.core.security import hash_password
    from app.models.user import ROLE_HR, AdminUser

    user = db.query(AdminUser).filter(AdminUser.username == SUPPORT_USERNAME).first()
    if user is None:
        user = AdminUser(username=SUPPORT_USERNAME, hashed_password=hash_password(secrets.token_urlsafe(48)),
                         role=ROLE_HR, is_active=False, must_change_password=False)
        db.add(user)
        db.flush()
    return user


def open_grant(grant: SupportGrant) -> tuple[str, str]:
    """The sign-in link for the customer's site and its token. The token
    rides in the URL fragment, which browsers never send to a server."""
    from app.core.security import create_access_token
    from app.models.user import ROLE_HR
    from app.services import audit

    if not is_active(grant):
        raise TenancyError("This support access has expired or was revoked.")
    tenant = tenancy.get_tenant(grant.tenant_slug)
    if tenant.status != tenancy.STATUS_ACTIVE:
        raise TenancyError(f"Customer '{tenant.slug}' is {tenant.status}.")
    expires = _aware(grant.expires_at)
    mode = "with changes allowed" if grant.allow_changes else "read-only"
    with tenancy.use_tenant(tenant):
        with tenancy.tenant_session(tenant.slug) as db:
            user = _ensure_support_login(db)
            audit.record(db, user, "support.visit", entity_type="support_access", entity_id=grant.id,
                         summary=f"Staunch support ({grant.staff_name}) opened your site, {mode}, until "
                                 f"{expires:%d %b %Y %H:%M} UTC. Reason: {grant.reason}")
            db.commit()
            token = create_access_token(
                subject=SUPPORT_USERNAME, expires_delta=expires - datetime.now(timezone.utc),
                extra_claims={"role": ROLE_HR, "tv": user.token_version or 0, "sga": grant.id,
                              "ro": not grant.allow_changes, "stf": grant.staff_name})
        base = tenancy.public_base_url()
    return f"{base.rstrip('/')}/support-login#token={token}", token


def grant_is_valid(grant_id: int) -> bool:
    tenant = tenancy.current_tenant()
    if tenant is None:
        return False
    key = (grant_id, tenant.slug)
    now = time.monotonic()
    cached = _checked.get(key)
    if cached and cached[0] > now:
        return cached[1]
    with control_session() as session:
        grant = session.get(SupportGrant, grant_id)
        valid = grant is not None and is_active(grant) and grant.tenant_slug == tenant.slug
    _checked[key] = (now + CHECK_CACHE_SECONDS, valid)
    return valid


def forget(grant_id: int) -> None:
    for key in [k for k in _checked if k[0] == grant_id]:
        _checked.pop(key, None)


def active_grants(session, staff_username: Optional[str] = None) -> list[SupportGrant]:
    now = datetime.now(timezone.utc)
    query = select(SupportGrant).where(SupportGrant.revoked_at.is_(None), SupportGrant.expires_at > now)
    if staff_username:
        query = query.where(SupportGrant.staff_username == staff_username)
    return list(session.scalars(query.order_by(SupportGrant.expires_at)))
