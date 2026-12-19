"""Runs a background job once for every active customer.

Each customer runs in its own context, up to JOB_CONCURRENCY at a time. A
Postgres advisory lock on the customer's database stops the same job from
running twice for one customer (a second worker, or the web process and the
worker both running jobs). In multi mode every run is recorded in the
control database's job_runs table.
"""
import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Callable, Iterator, Optional

from sqlalchemy import text

from app.core import tenancy
from app.core.config import settings

logger = logging.getLogger(__name__)

STATUS_SUCCEEDED = "Succeeded"
STATUS_FAILED = "Failed"
STATUS_SKIPPED = "Skipped"
SKIPPED = object()


def _lock_key(name: str) -> int:
    return int.from_bytes(hashlib.sha256(f"hrms-job:{name}".encode("utf-8")).digest()[:8], "big", signed=True)


@contextmanager
def job_lock(name: str) -> Iterator[bool]:
    """True when this process may run the job for the customer in context."""
    from app.core.db import current_engine

    engine = current_engine()
    if engine.dialect.name != "postgresql":
        yield True
        return
    key = _lock_key(name)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        acquired = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar())
        try:
            yield acquired
        finally:
            if acquired:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})


def _record(slug: str, job: str, status: str, started: datetime, error: Optional[str] = None) -> None:
    if not tenancy.is_multi_tenant():
        return
    try:
        from app.control.db import control_session
        from app.control.models import ControlJobRun

        with control_session() as session:
            session.add(ControlJobRun(tenant_slug=slug, job=job, status=status, started_at=started,
                                      finished_at=datetime.now(timezone.utc), error=error))
            session.commit()
    except Exception:
        logger.exception("Could not record job run %s for %s", job, slug)


def _run_one(tenant: tenancy.Tenant, name: str, job: Callable[[], object]) -> object:
    started = datetime.now(timezone.utc)
    with tenancy.use_tenant(tenant):
        try:
            with job_lock(name) as acquired:
                if not acquired:
                    logger.info("%s already running for customer %s; skipped", name, tenant.slug)
                    _record(tenant.slug, name, STATUS_SKIPPED, started, "Already running")
                    return SKIPPED
                result = job()
        except Exception as exc:
            logger.exception("%s failed for customer %s", name, tenant.slug)
            _record(tenant.slug, name, STATUS_FAILED, started, f"{type(exc).__name__}: {exc}"[:2000])
            return exc
    _record(tenant.slug, name, STATUS_SKIPPED if result is SKIPPED else STATUS_SUCCEEDED, started)
    return result


def run_for_customers(name: str, job: Callable[[], object], *, concurrency: Optional[int] = None) -> dict:
    """{customer code: job result, SKIPPED, or the exception it raised}."""
    try:
        tenants = tenancy.active_tenants()
    except Exception:
        logger.exception("%s: could not load the customer list", name)
        return {}
    if len(tenants) == 1:
        return {tenants[0].slug: _run_one(tenants[0], name, job)}
    workers = max(1, min(concurrency or settings.JOB_CONCURRENCY, len(tenants)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hrms-job") as pool:
        results = pool.map(lambda tenant: _run_one(tenant, name, job), tenants)
        return dict(zip((t.slug for t in tenants), results))
