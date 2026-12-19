"""In-memory snapshot of the control database, refreshed every
TENANT_CACHE_SECONDS. Requests look customers up here, not in the database.
If a refresh fails, the last snapshot keeps serving and a retry follows soon
after; with no snapshot at all the error is raised."""
import logging
import threading
import time
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.control.db import control_session
from app.control.models import ControlTenant
from app.control.sealing import unseal
from app.core.config import settings
from app.core.tenancy import ALL_MODULES, DOMAIN_APP, DOMAIN_CAREERS, STATUS_ACTIVE, Tenant

logger = logging.getLogger(__name__)

RETRY_AFTER_FAILURE_SECONDS = 5


def normalize_host(host: Optional[str]) -> str:
    host = (host or "").strip().lower()
    if host.startswith("["):
        host = host[1:host.find("]")] if "]" in host else host[1:]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.rstrip(".")


def _to_tenant(row: ControlTenant) -> Tenant:
    keys = tuple(unseal(k.key_sealed) for k in sorted(row.keys, key=lambda k: k.position, reverse=True))
    verified = [d for d in row.domains if d.verified_at is not None]
    hosts = tuple(d.host for d in verified)
    app_hosts = [d.host for d in verified if (d.kind or DOMAIN_APP) == DOMAIN_APP]
    careers = tuple(d.host for d in verified if d.kind == DOMAIN_CAREERS)
    primary = next((d.host for d in verified if d.is_primary and d.host in app_hosts),
                   app_hosts[0] if app_hosts else None)
    disabled = {m.module for m in row.modules if not m.enabled}
    return Tenant(slug=row.slug, name=row.name, status=row.status, database_url=unseal(row.database_url_sealed),
                  data_keys=keys, env_integrations=bool(row.env_integrations), hosts=hosts, primary_host=primary,
                  schema_revision=row.schema_revision, modules=ALL_MODULES - disabled, careers_hosts=careers)


def load_tenants() -> list[Tenant]:
    with control_session() as session:
        rows = session.scalars(
            select(ControlTenant).options(selectinload(ControlTenant.domains), selectinload(ControlTenant.keys),
                    selectinload(ControlTenant.modules))
        ).all()
        return [_to_tenant(row) for row in rows]


class TenantRegistry:
    def __init__(self, ttl_seconds: float):
        self.ttl = max(float(ttl_seconds), 0.0)
        self._lock = threading.Lock()
        self._next_refresh = 0.0
        self._loaded = False
        self._by_slug: dict[str, Tenant] = {}
        self._by_host: dict[str, Tenant] = {}

    def is_fresh(self) -> bool:
        return self._loaded and time.monotonic() < self._next_refresh

    def refresh(self) -> None:
        with self._lock:
            try:
                tenants = load_tenants()
            except Exception:
                if not self._loaded:
                    raise
                logger.exception("Could not refresh the customer list; serving the previous one")
                self._next_refresh = time.monotonic() + RETRY_AFTER_FAILURE_SECONDS
                return
            self._by_slug = {t.slug: t for t in tenants}
            self._by_host = {h: t for t in tenants for h in t.hosts}
            self._loaded = True
            self._next_refresh = time.monotonic() + self.ttl

    def invalidate(self) -> None:
        self._next_refresh = 0.0

    def _ensure(self) -> None:
        if not self.is_fresh():
            self.refresh()

    def by_host(self, host: Optional[str]) -> Optional[Tenant]:
        self._ensure()
        return self._by_host.get(normalize_host(host))

    def is_careers_host(self, host: Optional[str]) -> bool:
        tenant = self.by_host(host)
        return tenant is not None and normalize_host(host) in tenant.careers_hosts

    def by_slug(self, slug: str) -> Optional[Tenant]:
        self._ensure()
        return self._by_slug.get(slug)

    def all(self) -> list[Tenant]:
        self._ensure()
        return sorted(self._by_slug.values(), key=lambda t: t.slug)

    def active(self) -> list[Tenant]:
        self._ensure()
        return sorted((t for t in self._by_slug.values() if t.status == STATUS_ACTIVE), key=lambda t: t.slug)


_registry: Optional[TenantRegistry] = None
_registry_lock = threading.Lock()


def get_registry() -> TenantRegistry:
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = TenantRegistry(settings.TENANT_CACHE_SECONDS)
    return _registry


def reset_registry() -> None:
    global _registry
    with _registry_lock:
        _registry = None
