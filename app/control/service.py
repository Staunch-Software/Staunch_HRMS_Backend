"""Changes to the control database, shared by the command line and tests.
Each function takes an open control session and leaves the commit to the
caller."""
import re
from datetime import datetime, timezone
from typing import Iterable, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.models import ControlTenant, ControlTenantDomain, ControlTenantKey, ControlTenantModule
from app.control.registry import normalize_host
from app.control.sealing import new_key, seal
from app.core.tenancy import (
    DEFAULT_SLUG, DOMAIN_APP, DOMAIN_CAREERS, DOMAIN_KINDS, MODULES, STATUS_ACTIVE, STATUS_DELETING, STATUSES,
    STATUS_SUSPENDED, TenancyError,
)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,28}[a-z0-9]$")
HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
RESERVED_SLUGS = frozenset({
    DEFAULT_SLUG, "admin", "api", "app", "www", "mail", "smtp", "careers", "jobs", "static", "assets",
    "control", "support", "status", "help", "docs", "login", "auth",
})


def validate_slug(slug: str) -> str:
    slug = (slug or "").strip().lower()
    if not SLUG_RE.match(slug) or "--" in slug:
        raise TenancyError("Customer code must be 3-30 lowercase letters, digits or single hyphens, "
                           "starting and ending with a letter or digit.")
    if slug in RESERVED_SLUGS:
        raise TenancyError(f"'{slug}' is reserved; choose another customer code.")
    return slug


def validate_host(host: str) -> str:
    normalized = normalize_host(host)
    if not HOST_RE.match(normalized) or ("." not in normalized and normalized != "localhost"):
        raise TenancyError(f"'{host}' is not a valid host name.")
    return normalized


def get_tenant_row(session: Session, slug: str) -> ControlTenant:
    row = session.scalar(select(ControlTenant).where(ControlTenant.slug == slug))
    if row is None:
        raise TenancyError(f"Customer '{slug}' does not exist.")
    return row


def _check_status(status: str) -> str:
    if status not in STATUSES:
        raise TenancyError(f"Status must be one of: {', '.join(STATUSES)}.")
    return status


def _check_single_env_owner(session: Session, except_id: Optional[int] = None) -> None:
    query = select(ControlTenant.slug).where(ControlTenant.env_integrations.is_(True))
    if except_id is not None:
        query = query.where(ControlTenant.id != except_id)
    owner = session.scalar(query)
    if owner:
        raise TenancyError(f"Customer '{owner}' already uses the integration settings in .env; "
                           "only one customer can.")


def add_domain(session: Session, slug: str, host: str, primary: bool = False,
               verified: bool = True, kind: str = DOMAIN_APP) -> ControlTenantDomain:
    """verified=False for a customer's own domain: it is not routed until
    verify_domain() sees its DNS pointing at the server. kind "careers" is a
    candidate-portal host and is never the primary one."""
    tenant = get_tenant_row(session, slug)
    host = validate_host(host)
    if kind not in DOMAIN_KINDS:
        raise TenancyError(f"Unknown host name kind '{kind}'.")
    if kind == DOMAIN_CAREERS and primary:
        raise TenancyError("A careers host name cannot be the primary one.")
    taken = session.scalar(select(ControlTenantDomain).where(ControlTenantDomain.host == host))
    if taken is not None:
        raise TenancyError(f"Host '{host}' already belongs to a customer.")
    if primary and not verified:
        raise TenancyError("Only a verified host name can be the primary one.")
    if primary:
        for domain in tenant.domains:
            domain.is_primary = False
    has_primary = any(d.is_primary for d in tenant.domains)
    domain = ControlTenantDomain(host=host, kind=kind,
                                 is_primary=primary or (verified and not has_primary and kind == DOMAIN_APP),
                                 verified_at=datetime.now(timezone.utc) if verified else None)
    tenant.domains.append(domain)
    session.flush()
    return domain


def add_tenant(session: Session, *, slug: str, name: str, database_url: str, hosts: Sequence[str],
               data_keys: Optional[Iterable[str]] = None, env_integrations: bool = False,
               status: str = STATUS_ACTIVE) -> ControlTenant:
    """data_keys: the customer's existing field-encryption keys, primary
    first (as in FIELD_ENCRYPTION_KEY). None creates a fresh key."""
    slug = validate_slug(slug)
    if session.scalar(select(ControlTenant.id).where(ControlTenant.slug == slug)) is not None:
        raise TenancyError(f"Customer '{slug}' already exists.")
    if not (name or "").strip():
        raise TenancyError("Customer name is required.")
    if not (database_url or "").strip():
        raise TenancyError("Database URL is required.")
    if env_integrations:
        _check_single_env_owner(session)
    keys = [k.strip() for k in (data_keys or []) if k and k.strip()] or [new_key()]
    tenant = ControlTenant(slug=slug, name=name.strip(), status=_check_status(status),
                           database_url_sealed=seal(database_url.strip()), env_integrations=env_integrations)
    for position, key in enumerate(reversed(keys)):
        tenant.keys.append(ControlTenantKey(position=position, key_sealed=seal(key)))
    session.add(tenant)
    session.flush()
    for index, host in enumerate(hosts):
        add_domain(session, slug, host, primary=index == 0)
    return tenant


def set_status(session: Session, slug: str, status: str) -> ControlTenant:
    tenant = get_tenant_row(session, slug)
    tenant.status = _check_status(status)
    return tenant


def rotate_key(session: Session, slug: str) -> ControlTenantKey:
    """Adds a new primary data key. Old values stay readable with the older
    keys; re-encrypting them is a separate step."""
    tenant = get_tenant_row(session, slug)
    position = max((k.position for k in tenant.keys), default=-1) + 1
    key = ControlTenantKey(position=position, key_sealed=seal(new_key()))
    tenant.keys.append(key)
    session.flush()
    return key


def get_domain(session: Session, slug: str, domain_id: int) -> ControlTenantDomain:
    tenant = get_tenant_row(session, slug)
    domain = next((d for d in tenant.domains if d.id == domain_id), None)
    if domain is None:
        raise TenancyError("Host name not found for this customer.")
    return domain


def set_primary_domain(session: Session, slug: str, domain_id: int) -> ControlTenantDomain:
    domain = get_domain(session, slug, domain_id)
    if domain.verified_at is None:
        raise TenancyError("Verify the host name before making it primary.")
    if domain.kind == DOMAIN_CAREERS:
        raise TenancyError("A careers host name cannot be the primary one.")
    for other in domain.tenant.domains:
        other.is_primary = other.id == domain.id
    return domain


def remove_domain(session: Session, slug: str, domain_id: int) -> str:
    domain = get_domain(session, slug, domain_id)
    if domain.is_primary:
        raise TenancyError("The primary host name cannot be removed. Make another one primary first.")
    host = domain.host
    domain.tenant.domains.remove(domain)
    return host


def mark_domain_verified(session: Session, slug: str, domain_id: int) -> ControlTenantDomain:
    domain = get_domain(session, slug, domain_id)
    if domain.verified_at is None:
        domain.verified_at = datetime.now(timezone.utc)
    if domain.kind != DOMAIN_CAREERS and not any(d.is_primary for d in domain.tenant.domains):
        domain.is_primary = True
    return domain


def set_modules(session: Session, slug: str, enabled: dict) -> list[str]:
    """enabled: {module: bool}. Returns the modules that changed."""
    tenant = get_tenant_row(session, slug)
    unknown = set(enabled) - set(MODULES)
    if unknown:
        raise TenancyError(f"Unknown module(s): {', '.join(sorted(unknown))}.")
    rows = {m.module: m for m in tenant.modules}
    changed = []
    for module, on in enabled.items():
        current = rows[module].enabled if module in rows else True
        if bool(on) == current:
            continue
        if module in rows:
            rows[module].enabled = bool(on)
        else:
            tenant.modules.append(ControlTenantModule(module=module, enabled=bool(on)))
        changed.append(module)
    return changed


def enabled_modules(tenant: ControlTenant) -> list[str]:
    off = {m.module for m in tenant.modules if not m.enabled}
    return [m for m in MODULES if m not in off]


def suspend(session: Session, slug: str) -> ControlTenant:
    tenant = get_tenant_row(session, slug)
    if tenant.status != STATUS_ACTIVE:
        raise TenancyError(f"Only an Active customer can be suspended; '{slug}' is {tenant.status}.")
    tenant.status = STATUS_SUSPENDED
    return tenant


def resume(session: Session, slug: str) -> ControlTenant:
    tenant = get_tenant_row(session, slug)
    if tenant.status not in (STATUS_SUSPENDED, STATUS_DELETING):
        raise TenancyError(f"Only a Suspended customer or one waiting for deletion can be resumed; "
                           f"'{slug}' is {tenant.status}.")
    tenant.status = STATUS_ACTIVE
    tenant.deletion_requested_at = None
    return tenant
