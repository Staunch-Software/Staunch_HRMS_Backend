"""Database engines and sessions.

`engine` is the single-mode database (DATABASE_URL). In multi mode every
customer database gets its own small pool, created on first use and cached.
SessionLocal() and get_db() always open a session on the database of the
customer in context (app.core.tenancy), so request handlers, services and
scripts keep their existing code.
"""
import threading
from typing import Optional

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core import tenancy
from app.core.config import settings

TENANT_POOL_SIZE = 2
TENANT_MAX_OVERFLOW = 5


def _connect_args(url: str) -> dict:
    # check_same_thread=False is only needed for SQLite (local dev and tests).
    return {"check_same_thread": False} if url.startswith("sqlite") else {}


connect_args = _connect_args(settings.DATABASE_URL)
engine = create_engine(settings.DATABASE_URL, connect_args=connect_args)

_tenant_engines: dict[tuple[str, str], Engine] = {}
_engines_lock = threading.Lock()


def _create_tenant_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        return create_engine(url, connect_args=_connect_args(url))
    return create_engine(url, pool_pre_ping=True, pool_size=TENANT_POOL_SIZE, max_overflow=TENANT_MAX_OVERFLOW)


def engine_for(tenant: tenancy.Tenant) -> Engine:
    if tenant.is_default:
        return engine
    key = (tenant.slug, tenant.database_url)
    found = _tenant_engines.get(key)
    if found is not None:
        return found
    with _engines_lock:
        found = _tenant_engines.get(key)
        if found is None:
            for stale in [k for k in _tenant_engines if k[0] == tenant.slug]:
                _tenant_engines.pop(stale).dispose()
            found = _create_tenant_engine(tenant.database_url)
            _tenant_engines[key] = found
        return found


def dispose_tenant_engines(slug: Optional[str] = None) -> None:
    with _engines_lock:
        for key in [k for k in _tenant_engines if slug is None or k[0] == slug]:
            _tenant_engines.pop(key).dispose()


def current_engine() -> Engine:
    return engine_for(tenancy.require_tenant())


_maker = sessionmaker(autocommit=False, autoflush=False)


class _TenantSessionFactory:
    """Drop-in for the old sessionmaker: SessionLocal() binds to the database
    of the customer in context."""

    def __call__(self, **kwargs) -> Session:
        kwargs.setdefault("bind", current_engine())
        return _maker(**kwargs)


SessionLocal = _TenantSessionFactory()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
