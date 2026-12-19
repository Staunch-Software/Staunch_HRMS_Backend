"""Health of each customer for the provider console: schema version,
last attendance sync, emails that failed, database size, last backup and
background jobs that failed in the last 24 hours. Reads counts and dates
only, never HR data."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url

from app.control.backup import _parse_stamp
from app.control.db import control_session
from app.control.models import ControlJobRun
from app.control.schema import is_behind
from app.core import tenancy
from app.core.config import settings
from app.core.jobs import STATUS_FAILED


@dataclass
class CustomerHealth:
    slug: str
    name: str
    status: str
    schema_revision: Optional[str] = None
    schema_behind: bool = False
    last_sync_at: Optional[datetime] = None
    last_sync_status: Optional[str] = None
    failed_emails: int = 0
    queued_emails: int = 0
    database_bytes: Optional[int] = None
    last_backup_at: Optional[datetime] = None
    failed_jobs_24h: int = 0
    last_job_error: Optional[str] = None
    problems: list[str] = field(default_factory=list)
    error: Optional[str] = None

    def as_dict(self) -> dict:
        return asdict(self)


def last_backup(slug: str) -> Optional[datetime]:
    root = settings.BACKUP_DIR.strip()
    folder = Path(root) / slug if root else None
    if folder is None or not folder.is_dir():
        return None
    stamps = [s for s in (_parse_stamp(p) for p in folder.glob(f"{slug}-*.dump.enc")) if s is not None]
    return max(stamps) if stamps else None


def _database_bytes(db, database_url: str) -> Optional[int]:
    if db.bind.dialect.name == "postgresql":
        return int(db.execute(text("SELECT pg_database_size(current_database())")).scalar() or 0)
    path = make_url(database_url).database
    return Path(path).stat().st_size if path and Path(path).exists() else None


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def collect(tenant: tenancy.Tenant, now: Optional[datetime] = None) -> CustomerHealth:
    from app.models.attendance import AttendanceSyncRun
    from app.models.email import EmailMessage

    now = now or datetime.now(timezone.utc)
    health = CustomerHealth(slug=tenant.slug, name=tenant.name, status=tenant.status,
                            schema_revision=tenant.schema_revision,
                            schema_behind=is_behind(tenant.schema_revision))
    try:
        with control_session() as session:
            failed = session.scalars(
                select(ControlJobRun).where(ControlJobRun.tenant_slug == tenant.slug,
                                            ControlJobRun.status == STATUS_FAILED,
                                            ControlJobRun.started_at >= now - timedelta(hours=24))
                .order_by(ControlJobRun.started_at.desc())).all()
            health.failed_jobs_24h = len(failed)
            health.last_job_error = f"{failed[0].job}: {failed[0].error}"[:300] if failed else None
        health.last_backup_at = last_backup(tenant.slug)
        if tenant.status != tenancy.STATUS_PROVISIONING:
            with tenancy.tenant_session(tenant.slug) as db:
                run = db.scalars(select(AttendanceSyncRun).order_by(AttendanceSyncRun.started_at.desc())
                                 .limit(1)).first()
                if run is not None:
                    health.last_sync_at = _aware(run.finished_at or run.started_at)
                    health.last_sync_status = run.status
                counts = dict(db.execute(select(EmailMessage.status, func.count())
                                         .group_by(EmailMessage.status)).all())
                health.failed_emails = int(counts.get("FAILED", 0))
                health.queued_emails = int(counts.get("QUEUED", 0))
                health.database_bytes = _database_bytes(db, tenant.database_url)
    except Exception as exc:
        health.error = f"{type(exc).__name__}: {exc}"[:500]
    health.problems = problems(health, tenant, now)
    return health


def problems(health: CustomerHealth, tenant: tenancy.Tenant, now: datetime) -> list[str]:
    found = []
    if health.error:
        found.append("Health check failed")
    if health.schema_behind:
        found.append("Database behind the code")
    if health.failed_jobs_24h:
        found.append(f"{health.failed_jobs_24h} failed job(s) in 24 h")
    if health.failed_emails:
        found.append(f"{health.failed_emails} failed email(s)")
    if tenant.status == tenancy.STATUS_ACTIVE:
        if settings.BACKUP_DIR.strip() and (health.last_backup_at is None
                                            or health.last_backup_at < now - timedelta(hours=36)):
            found.append("No backup in 36 h")
        if "attendance" in tenant.modules and health.last_sync_status == "failed":
            found.append("Last attendance sync failed")
    return found


def collect_all(concurrency: int = 4) -> list[CustomerHealth]:
    tenants = tenancy.registry().all()
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        return list(pool.map(collect, tenants))
