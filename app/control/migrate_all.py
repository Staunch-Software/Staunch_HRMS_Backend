"""Release runner: migrates every customer database to the code's head.

    python -m app.control.cli migrate-all [--canary staunch] [--concurrency 4] [--backup-dir DIR]

Order: optional backup of each database, then the canary customer (the one
owning the .env integrations unless --canary says otherwise), then the rest
a few at a time. Any failure stops new migrations from starting; customers
already migrated keep working because migrations are additive. Restart the
web and worker services with the new code only after every customer
succeeded.
"""
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Optional

from app.control.db import control_session
from app.control.registry import get_registry
from app.control.schema import code_head, read_revision, run_alembic
from app.control import service
from app.core.tenancy import STATUS_ACTIVE, STATUS_SUSPENDED, Tenant, TenancyError

logger = logging.getLogger(__name__)

MIGRATED_STATUSES = (STATUS_ACTIVE, STATUS_SUSPENDED)


@dataclass
class MigrationResult:
    slug: str
    ok: Optional[bool]
    before: Optional[str]
    after: Optional[str]
    message: str = ""


def _all_tenants() -> list[Tenant]:
    registry = get_registry()
    registry.refresh()
    return [t for t in registry.all() if t.status in MIGRATED_STATUSES]


def _store(slug: str, revision: Optional[str], error: Optional[str]) -> None:
    with control_session() as session:
        row = service.get_tenant_row(session, slug)
        if revision:
            row.schema_revision = revision
        row.last_error = error
        session.commit()


def migrate_tenant(tenant: Tenant, runner: Callable[[str], tuple[bool, str]],
                   backup: Optional[Callable[[Tenant], object]] = None) -> MigrationResult:
    before = read_revision(tenant.database_url)
    try:
        if backup is not None:
            backup(tenant)
        ok, output = runner(tenant.slug)
    except Exception as exc:
        ok, output = False, f"{type(exc).__name__}: {exc}"
    after = read_revision(tenant.database_url)
    _store(tenant.slug, after, None if ok else output[-4000:])
    last_line = output.strip().splitlines()[-1] if output.strip() else ""
    return MigrationResult(tenant.slug, ok, before, after, "" if ok else last_line)


def migrate_all(canary: Optional[str] = None, concurrency: int = 4,
                runner: Callable[[str], tuple[bool, str]] = lambda slug: run_alembic(slug, "upgrade", "head"),
                backup: Optional[Callable[[Tenant], object]] = None) -> list[MigrationResult]:
    tenants = _all_tenants()
    if not tenants:
        return []
    if canary is None:
        canary = next((t.slug for t in tenants if t.env_integrations), tenants[0].slug)
    first = next((t for t in tenants if t.slug == canary), None)
    if first is None:
        raise TenancyError(f"Canary customer '{canary}' is not Active or Suspended.")
    rest = [t for t in tenants if t.slug != canary]

    results = [migrate_tenant(first, runner, backup)]
    if not results[0].ok:
        return results + [MigrationResult(t.slug, None, read_revision(t.database_url), None, "not started")
                          for t in rest]

    stop = threading.Event()

    def one(tenant: Tenant) -> MigrationResult:
        if stop.is_set():
            return MigrationResult(tenant.slug, None, read_revision(tenant.database_url), None, "not started")
        result = migrate_tenant(tenant, runner, backup)
        if not result.ok:
            stop.set()
        return result

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        results.extend(pool.map(one, rest))
    get_registry().invalidate()
    return results


def report(results: list[MigrationResult]) -> str:
    head = code_head()
    lines = [f"Code head: {head}"]
    for r in results:
        state = {True: "OK", False: "FAILED", None: "SKIPPED"}[r.ok]
        lines.append(f"{r.slug:<20} {state:<8} {r.before or '-'} -> {r.after or '-'}  {r.message}".rstrip())
    failed = [r.slug for r in results if r.ok is False]
    skipped = [r.slug for r in results if r.ok is None]
    if failed or skipped:
        lines.append(f"Stopped. Failed: {', '.join(failed) or 'none'}; not started: {', '.join(skipped) or 'none'}. "
                     "Fix the failure, run migrate-all again, and keep the old code running until it passes.")
    else:
        lines.append("Every customer is at head. Restart hrms-backend and hrms-worker with the new code.")
    return "\n".join(lines)

