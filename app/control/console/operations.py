"""Console: health of every customer, releases (migrate every customer)
and the console's own audit log."""
import json
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control import health as health_module
from app.control import migrate_all as release
from app.control.backup import backup_customer
from app.control.console import background
from app.control.console import security as sec
from app.control.db import control_session
from app.control.models import ProviderAudit, ProviderUser, ReleaseRun
from app.control.schema import code_head, is_behind
from app.core import tenancy
from app.core.config import settings
from app.core.tenancy import TenancyError

router = APIRouter(tags=["console-operations"])

RELEASE_KEY = "release"
STATUS_RUNNING, STATUS_SUCCEEDED, STATUS_FAILED = "Running", "Succeeded", "Failed"


@router.get("/health")
def all_health(_: ProviderUser = Depends(sec.any_role)):
    return [h.as_dict() for h in health_module.collect_all(concurrency=settings.JOB_CONCURRENCY)]


@router.get("/customers/{slug}/health")
def customer_health(slug: str, _: ProviderUser = Depends(sec.any_role)):
    try:
        tenant = tenancy.get_tenant(slug)
    except TenancyError:
        raise HTTPException(status_code=404, detail="Customer not found.")
    return health_module.collect(tenant).as_dict()


# --- releases -------------------------------------------------------------------

class ReleaseRead(BaseModel):
    id: int
    started_by: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    status: str
    canary: Optional[str] = None
    target_revision: Optional[str] = None
    results: list[dict] = []
    error: Optional[str] = None


class ReleaseStart(BaseModel):
    canary: Optional[str] = None
    backup: bool = True


def _release(run: ReleaseRun) -> ReleaseRead:
    return ReleaseRead(id=run.id, started_by=run.started_by, started_at=run.started_at, finished_at=run.finished_at,
                       status=run.status, canary=run.canary, target_revision=run.target_revision,
                       results=json.loads(run.results) if run.results else [], error=run.error)


@router.get("/releases/status")
def release_status(_: ProviderUser = Depends(sec.any_role)):
    customers = [{"slug": t.slug, "name": t.name, "status": t.status, "revision": t.schema_revision,
                  "behind": t.status != tenancy.STATUS_PROVISIONING and is_behind(t.schema_revision)}
                 for t in tenancy.registry().all()]
    return {"code_head": code_head(), "running": background.is_running(RELEASE_KEY), "customers": customers}


@router.get("/releases", response_model=list[ReleaseRead])
def list_releases(_: ProviderUser = Depends(sec.any_role), session: Session = Depends(sec.get_session)):
    return [_release(r) for r in session.scalars(select(ReleaseRun).order_by(ReleaseRun.id.desc()).limit(20))]


@router.get("/releases/{run_id}", response_model=ReleaseRead)
def get_release(run_id: int, _: ProviderUser = Depends(sec.any_role), session: Session = Depends(sec.get_session)):
    run = session.get(ReleaseRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Release run not found.")
    return _release(run)


def _run_release(run_id: int, canary: Optional[str], backup: bool) -> None:
    backup_fn = None
    if backup and settings.BACKUP_DIR.strip():
        from pathlib import Path

        root = Path(settings.BACKUP_DIR.strip())
        backup_fn = lambda tenant: backup_customer(tenant, root)  # noqa: E731
    status, error, results = STATUS_FAILED, None, []
    try:
        results = release.migrate_all(canary=canary, concurrency=settings.JOB_CONCURRENCY, backup=backup_fn)
        status = STATUS_SUCCEEDED if all(r.ok for r in results) else STATUS_FAILED
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:2000]
    with control_session() as session:
        run = session.get(ReleaseRun, run_id)
        run.status = status
        run.error = error
        run.results = json.dumps([asdict(r) for r in results])
        run.finished_at = datetime.now(timezone.utc)
        session.commit()


@router.post("/releases", response_model=ReleaseRead, status_code=202)
def start_release(payload: ReleaseStart, request: Request, user: ProviderUser = Depends(sec.owner_only),
                  session: Session = Depends(sec.get_session)):
    if background.is_running(RELEASE_KEY):
        raise HTTPException(status_code=409, detail="A release is already running.")
    if payload.canary:
        try:
            tenancy.get_tenant(payload.canary)
        except TenancyError:
            raise HTTPException(status_code=400, detail="Unknown canary customer.")
    run = ReleaseRun(started_by=user.username, status=STATUS_RUNNING, canary=payload.canary,
                     target_revision=code_head())
    session.add(run)
    sec.record(session, user.username, "release.start",
               f"Started migrating every customer to {run.target_revision}"
               + (f", canary {payload.canary}" if payload.canary else "")
               + (", with backups" if payload.backup and settings.BACKUP_DIR.strip()
                  else ", backups skipped (BACKUP_DIR not set)" if payload.backup else ", without backups"),
               request=request)
    session.commit()
    run_id, canary, backup = run.id, payload.canary, payload.backup
    if not background.start(RELEASE_KEY, lambda: _run_release(run_id, canary, backup)):
        run.status, run.error = STATUS_FAILED, "Another release started at the same time."
        session.commit()
        raise HTTPException(status_code=409, detail="A release is already running.")
    session.refresh(run)
    return _release(run)


# --- audit ----------------------------------------------------------------------

@router.get("/audit")
def audit_log(slug: Optional[str] = None, limit: int = Query(100, ge=1, le=500),
              _: ProviderUser = Depends(sec.any_role), session: Session = Depends(sec.get_session)):
    query = select(ProviderAudit).order_by(ProviderAudit.id.desc()).limit(limit)
    if slug:
        query = query.where(ProviderAudit.tenant_slug == slug)
    return [{"id": a.id, "at": a.at, "actor": a.actor, "action": a.action, "tenant_slug": a.tenant_slug,
             "summary": a.summary, "ip_address": a.ip_address} for a in session.scalars(query)]
