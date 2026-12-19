"""Which customer (tenant) the current request or job belongs to.

Single mode (the default) behaves exactly as before: one implicit customer
using DATABASE_URL, FIELD_ENCRYPTION_KEY and the integration settings in
.env. Multi mode picks the customer from the request's host name (see
app/core/tenant_middleware.py) or, for background jobs and scripts, from
tenant_session() / for_each_tenant(). Outside a customer context in multi
mode, opening a database session or touching encrypted data fails instead of
falling back to some default database.
"""
import hashlib
import hmac
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional

from app.core.config import Settings, settings

logger = logging.getLogger(__name__)

STATUS_PROVISIONING = "Provisioning"
STATUS_ACTIVE = "Active"
STATUS_SUSPENDED = "Suspended"
STATUS_DELETING = "Deleting"
STATUSES = (STATUS_PROVISIONING, STATUS_ACTIVE, STATUS_SUSPENDED, STATUS_DELETING)

# Modules a customer can have switched on. The plan default is every module;
# a module that is off hides its menus and its APIs answer 403.
MODULES = {
    "payroll": "Payroll",
    "leave": "Leave",
    "attendance": "Attendance",
    "icici": "ICICI bank payments",
    "recruitment": "Recruitment",
    "whatsapp": "WhatsApp",
}
ALL_MODULES = frozenset(MODULES)

# Host name kinds. A careers host serves the candidate portal: it reaches only
# the public API and the server-rendered job pages, never the HR app's API.
DOMAIN_APP = "app"
DOMAIN_CAREERS = "careers"
DOMAIN_KINDS = (DOMAIN_APP, DOMAIN_CAREERS)
CAREERS_PATH_PREFIXES = ("/api/v1/public/", "/careers/")
CAREERS_PATHS = frozenset({"/careers", "/health"})


def careers_path_allowed(path: str) -> bool:
    return path in CAREERS_PATHS or path.startswith(CAREERS_PATH_PREFIXES)

DEFAULT_SLUG = "default"

# Integration settings in .env that belong to one company. In multi mode only
# a customer flagged env_integrations (the original Staunch installation)
# sees them; every other customer sees them blank, i.e. "not configured".
ENV_INTEGRATION_FIELDS = (
    "ICICI_API_KEY", "ICICI_CORP_ID", "ICICI_USER_ID", "ICICI_AGGR_ID", "ICICI_AGGR_NAME", "ICICI_URN",
    "ICICI_RSA_PUBLIC_KEY_PEM", "ICICI_RSA_PRIVATE_KEY_PEM", "ICICI_BANK_CERT_PATH",
    "ICICI_CLIENT_PRIVATE_KEY_PATH", "ICICI_CALLBACK_TOKEN", "ICICI_CALLBACK_ALLOWED_IPS",
    "MATRIX_API_USERNAME", "MATRIX_API_PASSWORD",
    "EMAIL_OAUTH_TENANT_ID", "EMAIL_OAUTH_CLIENT_ID", "EMAIL_OAUTH_CLIENT_SECRET",
)


class TenancyError(RuntimeError):
    pass


class NoTenantError(TenancyError):
    pass


class UnknownTenantError(TenancyError):
    pass


@dataclass(frozen=True)
class Tenant:
    slug: str
    name: str
    status: str
    database_url: str = field(repr=False)
    data_keys: tuple[str, ...] = field(repr=False)
    env_integrations: bool = False
    hosts: tuple[str, ...] = ()
    primary_host: Optional[str] = None
    schema_revision: Optional[str] = None
    modules: frozenset = ALL_MODULES
    careers_hosts: tuple[str, ...] = ()

    @property
    def is_default(self) -> bool:
        return self.slug == DEFAULT_SLUG and not is_multi_tenant()


_current: ContextVar[Optional[Tenant]] = ContextVar("current_tenant", default=None)


def is_multi_tenant() -> bool:
    return (settings.TENANCY_MODE or "single").strip().lower() == "multi"


def module_enabled(name: str) -> bool:
    """Single mode, and code running outside a request, see every module."""
    if not is_multi_tenant():
        return True
    tenant = _current.get()
    return tenant is None or name in tenant.modules


def default_tenant() -> Tenant:
    return Tenant(slug=DEFAULT_SLUG, name="Default", status=STATUS_ACTIVE, database_url=settings.DATABASE_URL,
                  data_keys=(), env_integrations=True)


def current_tenant() -> Optional[Tenant]:
    """The customer in context; in single mode the implicit default customer."""
    tenant = _current.get()
    if tenant is None and not is_multi_tenant():
        return default_tenant()
    return tenant


def require_tenant() -> Tenant:
    tenant = current_tenant()
    if tenant is None:
        raise NoTenantError("No customer is selected for this operation.")
    return tenant


@contextmanager
def use_tenant(tenant: Tenant) -> Iterator[Tenant]:
    token = _current.set(tenant)
    try:
        yield tenant
    finally:
        _current.reset(token)


def registry():
    from app.control.registry import get_registry

    return get_registry()


def get_tenant(slug: str) -> Tenant:
    if not is_multi_tenant():
        if slug in (None, "", DEFAULT_SLUG):
            return default_tenant()
        raise UnknownTenantError(f"Customer '{slug}' does not exist: TENANCY_MODE is single.")
    tenant = registry().by_slug(slug)
    if tenant is None:
        raise UnknownTenantError(f"Customer '{slug}' does not exist.")
    return tenant


@contextmanager
def tenant_session(slug: Optional[str] = None):
    """A database session on one customer's database, with that customer in
    context for the duration (encryption keys, links, integrations)."""
    tenant = get_tenant(slug or DEFAULT_SLUG)
    with use_tenant(tenant):
        from app.core.db import SessionLocal

        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()


def active_tenants(env_integrations_only: bool = False) -> list[Tenant]:
    if not is_multi_tenant():
        return [default_tenant()]
    tenants = registry().active()
    return [t for t in tenants if t.env_integrations] if env_integrations_only else tenants


def for_each_tenant(job: Callable[[], object], *, env_integrations_only: bool = False,
                    name: Optional[str] = None) -> dict[str, object]:
    """Runs a background job once per active customer, each in its own
    customer context. One customer's failure is logged and never stops the
    rest. Returns {slug: result or the exception}."""
    if not is_multi_tenant():
        return {DEFAULT_SLUG: job()}
    label = name or getattr(job, "__name__", "job")
    results: dict[str, object] = {}
    try:
        tenants = active_tenants(env_integrations_only)
    except Exception:
        logger.exception("%s: could not load the customer list", label)
        return results
    for tenant in tenants:
        try:
            with use_tenant(tenant):
                results[tenant.slug] = job()
        except Exception as exc:
            logger.exception("%s failed for customer %s", label, tenant.slug)
            results[tenant.slug] = exc
    return results


def jwt_signing_key(tenant: Optional[Tenant] = None) -> str:
    """Single mode: JWT_SECRET_KEY as before. Multi mode: a key derived per
    customer, so a token signed for one customer never verifies on another."""
    if not is_multi_tenant():
        return settings.JWT_SECRET_KEY
    tenant = tenant or require_tenant()
    return hmac.new(settings.JWT_SECRET_KEY.encode("utf-8"), f"tenant-jwt:{tenant.slug}".encode("utf-8"),
                    hashlib.sha256).hexdigest()


def integration_settings(db=None) -> Settings:
    """The settings object integrations (ICICI, Matrix, Outlook OAuth) should
    read for the customer in context.

    Base: the .env values in single mode and for the customer flagged
    env_integrations; blank ("not configured") for every other customer.
    On top of that, each integration enabled on Settings > Integrations (a
    row in the customer's own database) replaces its .env values. Pass the
    request's session as db; without one, multi mode opens its own and
    single mode uses .env only.
    """
    tenant = current_tenant()
    if not is_multi_tenant() or (tenant is not None and tenant.env_integrations):
        base = settings
    else:
        blank = {name: "" for name in ENV_INTEGRATION_FIELDS}
        blank["EMAIL_SMTP_AUTH_MODE"] = "PASSWORD"
        base = settings.model_copy(update=blank)
    if db is None and not is_multi_tenant():
        return base
    from app.services.integrations import overlay

    return overlay(base, db)


def public_base_url() -> str:
    """Base address for links in emails: APP_BASE_URL in single mode, the
    customer's primary host name in multi mode."""
    if not is_multi_tenant():
        return settings.APP_BASE_URL
    tenant = require_tenant()
    host = tenant.primary_host or (tenant.hosts[0] if tenant.hosts else None)
    if host:
        return f"https://{host}"
    if tenant.env_integrations:
        return settings.APP_BASE_URL
    raise TenancyError(f"Customer '{tenant.slug}' has no host name, so links cannot be built.")


def candidate_base_url() -> str:
    """Base address for links sent to candidates (careers, pre-joining): the
    customer's candidate portal host when it has one, else public_base_url()."""
    if is_multi_tenant():
        tenant = require_tenant()
        if tenant.careers_hosts:
            return f"https://{tenant.careers_hosts[0]}"
    return public_base_url()
