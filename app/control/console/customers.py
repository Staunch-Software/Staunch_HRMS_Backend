"""Console: customers, their plan and modules, host names, provisioning,
suspension and deletion."""
import socket
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control import provision as prov
from app.control import service
from app.control.console import background
from app.control.console import security as sec
from app.control.models import ControlTenant, ControlTenantDomain, ProviderUser
from app.control.registry import get_registry
from app.control.schema import code_head, is_behind
from app.control.sealing import seal, unseal
from app.core import tenancy
from app.core.config import settings
from app.core.tenancy import MODULES, TenancyError

router = APIRouter(prefix="/customers", tags=["console-customers"])

PLANS = ("standard", "trial")


class DomainRead(BaseModel):
    id: int
    host: str
    kind: str = tenancy.DOMAIN_APP
    is_primary: bool
    verified: bool
    verified_at: Optional[datetime] = None
    dns_record: Optional[str] = None


class CustomerRead(BaseModel):
    slug: str
    name: str
    status: str
    plan: str
    modules: list[str]
    primary_host: Optional[str] = None
    domains: list[DomainRead]
    schema_revision: Optional[str] = None
    schema_behind: bool
    provision_step: int
    provisioning_running: bool
    last_error: Optional[str] = None
    deletion_requested_at: Optional[datetime] = None
    deletion_due: Optional[datetime] = None
    first_login_ready: bool
    env_integrations: bool
    created_at: datetime


class CustomerCreate(BaseModel):
    slug: str
    name: str = Field(min_length=2, max_length=200)
    plan: str = "standard"
    modules: Optional[list[str]] = None
    hr_username: str = prov.DEFAULT_HR_USERNAME


class CustomerUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=200)
    plan: Optional[str] = None
    modules: Optional[dict[str, bool]] = None


class Confirm(BaseModel):
    confirm: str


class DomainCreate(BaseModel):
    host: str
    kind: str = tenancy.DOMAIN_APP


class FirstLogin(BaseModel):
    username: str
    temporary_password: str
    sign_in_url: Optional[str] = None


def _bad(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def platform_host(slug: str) -> Optional[str]:
    base = settings.TENANT_BASE_DOMAIN.strip().lower()
    return f"{slug}.{base}" if base else None


def careers_platform_host(slug: str) -> Optional[str]:
    base = settings.TENANT_CAREERS_BASE_DOMAIN.strip().lower()
    return f"{slug}.{base}" if base else None


def dns_record(slug: str, host: str, kind: str = tenancy.DOMAIN_APP) -> str:
    target = careers_platform_host(slug) if kind == tenancy.DOMAIN_CAREERS else platform_host(slug)
    if target and host != target:
        return f"CNAME  {host}  ->  {target}"
    ips = settings.server_public_ips
    return f"A  {host}  ->  {', '.join(ips)}" if ips else "Point this name at the server's public IP address."


def _domain(slug: str, d: ControlTenantDomain) -> DomainRead:
    kind = d.kind or tenancy.DOMAIN_APP
    return DomainRead(id=d.id, host=d.host, kind=kind, is_primary=d.is_primary, verified=d.verified_at is not None,
                      verified_at=d.verified_at, dns_record=None if d.verified_at else dns_record(slug, d.host, kind))


def to_read(row: ControlTenant) -> CustomerRead:
    requested = _aware(row.deletion_requested_at)
    primary = next((d.host for d in row.domains if d.is_primary and d.verified_at), None)
    return CustomerRead(
        slug=row.slug, name=row.name, status=row.status, plan=row.plan or "standard",
        modules=service.enabled_modules(row), primary_host=primary,
        domains=[_domain(row.slug, d) for d in row.domains], schema_revision=row.schema_revision,
        schema_behind=row.status != tenancy.STATUS_PROVISIONING and is_behind(row.schema_revision),
        provision_step=row.provision_step or 0, provisioning_running=background.is_running(f"provision:{row.slug}"),
        last_error=row.last_error, deletion_requested_at=requested,
        deletion_due=requested + timedelta(days=settings.TENANT_DELETION_GRACE_DAYS) if requested else None,
        first_login_ready=bool(row.first_login_sealed), env_integrations=bool(row.env_integrations),
        created_at=row.created_at)


def _row(session: Session, slug: str) -> ControlTenant:
    try:
        return service.get_tenant_row(session, slug)
    except TenancyError:
        raise HTTPException(status_code=404, detail="Customer not found.")


def _changed(session: Session, row: ControlTenant) -> CustomerRead:
    session.commit()
    get_registry().invalidate()
    session.refresh(row)
    return to_read(row)


@router.get("", response_model=list[CustomerRead])
def list_customers(_: ProviderUser = Depends(sec.any_role), session: Session = Depends(sec.get_session)):
    return [to_read(r) for r in session.scalars(select(ControlTenant).order_by(ControlTenant.slug))]


@router.get("/options")
def options(_: ProviderUser = Depends(sec.any_role)):
    return {"plans": list(PLANS), "modules": [{"key": k, "label": v} for k, v in MODULES.items()],
            "base_domain": settings.TENANT_BASE_DOMAIN.strip().lower() or None, "code_head": code_head(),
            "support_max_hours": settings.SUPPORT_ACCESS_MAX_HOURS}


@router.get("/{slug}", response_model=CustomerRead)
def get_customer(slug: str, _: ProviderUser = Depends(sec.any_role), session: Session = Depends(sec.get_session)):
    return to_read(_row(session, slug))


def _run_provisioning(slug: str, name: str, hr_username: str) -> None:
    result = prov.provision(slug, name, hr_username=hr_username)
    if result.temporary_password:
        prov._update(slug, first_login_username=result.hr_username,
                     first_login_sealed=seal(result.temporary_password))


@router.post("", response_model=CustomerRead, status_code=202)
def create_customer(payload: CustomerCreate, request: Request, user: ProviderUser = Depends(sec.owner_only),
                    session: Session = Depends(sec.get_session)):
    if payload.plan not in PLANS:
        raise HTTPException(status_code=400, detail=f"Plan must be one of: {', '.join(PLANS)}.")
    if not settings.TENANT_BASE_DOMAIN.strip():
        raise HTTPException(status_code=400, detail="Set TENANT_BASE_DOMAIN on the server first.")
    if not settings.PROVISIONING_DATABASE_URL.strip():
        raise HTTPException(status_code=400, detail="Set PROVISIONING_DATABASE_URL on the server first.")
    username = payload.hr_username.strip().lower()
    if not username or len(username) > 150 or " " in username:
        raise HTTPException(status_code=400, detail="Enter a first HR username without spaces.")
    try:
        slug = service.validate_slug(payload.slug)
        if session.scalar(select(ControlTenant.id).where(ControlTenant.slug == slug)) is not None:
            raise TenancyError(f"Customer '{slug}' already exists.")
        session.rollback()  # SQLite: let the other session write
        prov.register_customer(slug, payload.name.strip())
    except TenancyError as exc:
        raise _bad(exc)
    session.expire_all()
    row = _row(session, slug)
    row.plan = payload.plan
    if payload.modules is not None:
        try:
            service.set_modules(session, slug, {m: m in payload.modules for m in MODULES})
        except TenancyError as exc:
            raise _bad(exc)
    sec.record(session, user.username, "customer.create", f"Created customer {slug} ({row.name}), plan "
               f"{row.plan}; provisioning started", slug, request)
    session.commit()
    session.refresh(row)
    # The thread must not touch this request's session: capture plain values first.
    name = row.name
    background.start(f"provision:{slug}", lambda: _run_provisioning(slug, name, username))
    return to_read(row)


@router.post("/{slug}/resume-provisioning", response_model=CustomerRead, status_code=202)
def resume_provisioning(slug: str, request: Request, user: ProviderUser = Depends(sec.owner_only),
                        session: Session = Depends(sec.get_session)):
    row = _row(session, slug)
    if row.status != tenancy.STATUS_PROVISIONING:
        raise HTTPException(status_code=409, detail=f"Customer is {row.status}, not being set up.")
    name = row.name
    if not background.start(f"provision:{slug}", lambda: _run_provisioning(slug, name, prov.DEFAULT_HR_USERNAME)):
        raise HTTPException(status_code=409, detail="Provisioning is already running.")
    sec.record(session, user.username, "customer.provision_resume", f"Resumed provisioning of {slug}", slug,
               request)
    return _changed(session, row)


@router.post("/{slug}/first-login", response_model=FirstLogin)
def reveal_first_login(slug: str, request: Request, user: ProviderUser = Depends(sec.owner_only),
                       session: Session = Depends(sec.get_session)):
    """Shown once, then forgotten: pass it to the customer's HR contact."""
    row = _row(session, slug)
    if not row.first_login_sealed:
        raise HTTPException(status_code=404, detail="No first login waiting to be shown.")
    password = unseal(row.first_login_sealed)
    username = row.first_login_username or prov.DEFAULT_HR_USERNAME
    row.first_login_sealed = None
    sec.record(session, user.username, "customer.first_login_shown",
               f"Showed the first HR login ({username}) of {slug}", slug, request)
    session.commit()
    primary = next((d.host for d in row.domains if d.is_primary and d.verified_at), None)
    return FirstLogin(username=username, temporary_password=password,
                      sign_in_url=f"https://{primary}/" if primary else None)


@router.put("/{slug}", response_model=CustomerRead)
def update_customer(slug: str, payload: CustomerUpdate, request: Request,
                    user: ProviderUser = Depends(sec.require_role(sec.ROLE_OWNER, sec.ROLE_BILLING)),
                    session: Session = Depends(sec.get_session)):
    row = _row(session, slug)
    notes = []
    if payload.name is not None and payload.name.strip() != row.name:
        row.name = payload.name.strip()
        notes.append(f"name '{row.name}'")
    if payload.plan is not None and payload.plan != row.plan:
        if payload.plan not in PLANS:
            raise HTTPException(status_code=400, detail=f"Plan must be one of: {', '.join(PLANS)}.")
        row.plan = payload.plan
        notes.append(f"plan {row.plan}")
    if payload.modules is not None:
        try:
            changed = service.set_modules(session, slug, payload.modules)
        except TenancyError as exc:
            raise _bad(exc)
        notes += [f"{MODULES[m]} {'on' if payload.modules[m] else 'off'}" for m in changed]
    if notes:
        sec.record(session, user.username, "customer.update", f"{slug}: " + "; ".join(notes), slug, request)
    return _changed(session, row)


@router.post("/{slug}/suspend", response_model=CustomerRead)
def suspend(slug: str, request: Request, user: ProviderUser = Depends(sec.owner_only),
            session: Session = Depends(sec.get_session)):
    try:
        row = service.suspend(session, slug)
    except TenancyError as exc:
        raise _bad(exc)
    sec.record(session, user.username, "customer.suspend", f"Suspended {slug}", slug, request)
    return _changed(session, row)


@router.post("/{slug}/resume", response_model=CustomerRead)
def resume(slug: str, request: Request, user: ProviderUser = Depends(sec.owner_only),
           session: Session = Depends(sec.get_session)):
    try:
        row = service.resume(session, slug)
    except TenancyError as exc:
        raise _bad(exc)
    sec.record(session, user.username, "customer.resume", f"Resumed {slug}", slug, request)
    return _changed(session, row)


@router.post("/{slug}/request-deletion", response_model=CustomerRead)
def request_deletion(slug: str, payload: Confirm, request: Request, user: ProviderUser = Depends(sec.owner_only),
                     session: Session = Depends(sec.get_session)):
    row = _row(session, slug)
    if payload.confirm.strip() != slug:
        raise HTTPException(status_code=400, detail="Type the customer code to confirm.")
    if row.env_integrations:
        raise HTTPException(status_code=400, detail="The original Staunch installation cannot be deleted here.")
    if row.status not in (tenancy.STATUS_ACTIVE, tenancy.STATUS_SUSPENDED):
        raise HTTPException(status_code=409, detail=f"Customer is {row.status}.")
    row.status = tenancy.STATUS_DELETING
    row.deletion_requested_at = datetime.now(timezone.utc)
    sec.record(session, user.username, "customer.request_deletion",
               f"Requested deletion of {slug}; grace period {settings.TENANT_DELETION_GRACE_DAYS} days", slug, request)
    return _changed(session, row)


@router.post("/{slug}/delete", status_code=204)
def delete_customer(slug: str, payload: Confirm, request: Request, user: ProviderUser = Depends(sec.owner_only),
                    session: Session = Depends(sec.get_session)):
    """Drops the database and the keys. Only after the grace period, or for
    a customer whose setup never finished."""
    row = _row(session, slug)
    if payload.confirm.strip() != slug:
        raise HTTPException(status_code=400, detail="Type the customer code to confirm.")
    if background.is_running(f"provision:{slug}"):
        raise HTTPException(status_code=409, detail="Provisioning is running; wait for it to finish.")
    if row.env_integrations:
        raise HTTPException(status_code=400, detail="The original Staunch installation cannot be deleted here.")
    session.rollback()
    try:
        prov.deprovision(slug)
    except TenancyError as exc:
        raise _bad(exc)
    sec.record(session, user.username, "customer.delete",
               f"Deleted {slug}: database, role and data keys removed", slug, request)
    session.commit()


# --- host names ---------------------------------------------------------------

def resolve(host: str) -> set[str]:
    try:
        return {info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}
    except socket.gaierror:
        return set()


def expected_addresses(slug: str) -> set[str]:
    ips = set(settings.server_public_ips)
    target = platform_host(slug)
    if not ips and target:
        ips = resolve(target)
    return ips


@router.post("/{slug}/domains", response_model=CustomerRead, status_code=201)
def add_domain(slug: str, payload: DomainCreate, request: Request, user: ProviderUser = Depends(sec.owner_only),
               session: Session = Depends(sec.get_session)):
    row = _row(session, slug)
    try:
        domain = service.add_domain(session, slug, payload.host, verified=False, kind=payload.kind)
    except TenancyError as exc:
        raise _bad(exc)
    what = "careers host name" if domain.kind == tenancy.DOMAIN_CAREERS else "host name"
    sec.record(session, user.username, "domain.add", f"Added {what} {domain.host} to {slug} (not verified)",
               slug, request)
    return _changed(session, row)


@router.post("/{slug}/domains/{domain_id}/verify", response_model=CustomerRead)
def verify_domain(slug: str, domain_id: int, request: Request, user: ProviderUser = Depends(sec.owner_only),
                  session: Session = Depends(sec.get_session)):
    row = _row(session, slug)
    try:
        domain = service.get_domain(session, slug, domain_id)
    except TenancyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    found = resolve(domain.host)
    expected = expected_addresses(slug)
    if not expected:
        raise HTTPException(status_code=400, detail="Set SERVER_PUBLIC_IPS on the server so host names can be "
                                                    "checked.")
    if not found:
        raise HTTPException(status_code=400, detail=f"{domain.host} does not resolve yet. DNS changes can take "
                                                    "up to a few hours.")
    if not found <= expected:
        raise HTTPException(status_code=400, detail=f"{domain.host} points to {', '.join(sorted(found))}, not to "
                                                    f"this server ({', '.join(sorted(expected))}).")
    service.mark_domain_verified(session, slug, domain_id)
    sec.record(session, user.username, "domain.verify", f"Verified host name {domain.host} of {slug}", slug,
               request)
    return _changed(session, row)


@router.post("/{slug}/domains/{domain_id}/primary", response_model=CustomerRead)
def make_primary(slug: str, domain_id: int, request: Request, user: ProviderUser = Depends(sec.owner_only),
                 session: Session = Depends(sec.get_session)):
    row = _row(session, slug)
    try:
        domain = service.set_primary_domain(session, slug, domain_id)
    except TenancyError as exc:
        raise _bad(exc)
    sec.record(session, user.username, "domain.primary", f"{domain.host} is now the primary host name of {slug}",
               slug, request)
    return _changed(session, row)


@router.delete("/{slug}/domains/{domain_id}", response_model=CustomerRead)
def remove_domain(slug: str, domain_id: int, request: Request, user: ProviderUser = Depends(sec.owner_only),
                  session: Session = Depends(sec.get_session)):
    row = _row(session, slug)
    try:
        host = service.remove_domain(session, slug, domain_id)
    except TenancyError as exc:
        raise _bad(exc)
    sec.record(session, user.username, "domain.remove", f"Removed host name {host} from {slug}", slug, request)
    return _changed(session, row)
