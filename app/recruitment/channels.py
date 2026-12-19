"""Durable channel work. Only installed, approved adapters can enqueue or execute it."""
import random
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal, Protocol

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from .api import Access, Db
from .common import admin, alert, finish, found, lock_company, log, now, owned, published, require, utc
from .models import Opening, RecruitmentTenant
from .records import BoardOperation, CompanySettings, Posting
from .vacancies import channels

router = APIRouter()
BOARDS = ("LINKEDIN", "NAUKRI")
TARGETS = {"PUBLISH":"LIVE", "UPDATE":"LIVE", "RESUME":"LIVE", "PAUSE":"PAUSED", "CLOSE":"CLOSED"}
PENDING = ("QUEUED", "RETRY", "CHECK", "RUNNING")
LIMIT = 6


@dataclass(frozen=True)
class Connection:
    reference: str
    enabled: bool
    supported: frozenset[str]
    # A certified adapter must affirm that an action is free for this account.
    free: frozenset[str]


@dataclass(frozen=True)
class Result:
    code: str
    external_id: str | None = None
    correlation: str | None = None
    retry_after: int = 0


class Adapter(Protocol):
    def connection(self, tenant_id: int) -> Connection | None: ...
    def execute(self, tenant_id: int, account: str, operation: str, key: str,
                opening_id: int, version: int, external_id: str | None) -> Result: ...
    def reconcile(self, tenant_id: int, account: str, key: str, external_id: str | None) -> Result: ...


# No partner endpoint, credentials, customer entitlement or automatic spending by default.
ADAPTERS: dict[str, Adapter] = {}


def connection(tenant_id, channel):
    adapter = ADAPTERS.get(channel)
    if adapter:
        try:
            info = adapter.connection(tenant_id)
        except Exception:
            return None
        if info and info.enabled and info.reference:
            return info
    return None


class Command(BaseModel):
    channel: Literal["LINKEDIN","NAUKRI"]
    action: Literal["PUBLISH","UPDATE","RESUME","PAUSE","CLOSE"]
    version: int
    authorize_charge: bool = False


@router.get("/channels")
def status(db: Db, access: Access):
    access.require_hr()
    tid = access.tenant.id
    boards = []
    for name in BOARDS:
        info = connection(tid, name)
        boards.append(dict(name=name, enabled=bool(info), supported=sorted(info.supported.intersection(TARGETS)) if info else [],
                           free=sorted(info.free) if info else []))
    history = db.scalars(select(BoardOperation).where(BoardOperation.tenant_id == tid)
                         .order_by(BoardOperation.id.desc()).limit(100))
    return dict(boards=boards, operations=[dict(id=o.id, channel=o.channel, action=o.action,
        opening_id=o.opening_id, version=o.version, state=o.state, attempts=o.attempts,
        result=o.error, next_at=o.next_at, charge_authorized=bool(o.authorized_by)) for o in history])


def queue(db, tenant, job, posting, info, action, version, actor=None):
    last = db.scalar(select(BoardOperation).where(BoardOperation.posting_id == posting.id)
                     .order_by(BoardOperation.id.desc()).limit(1))
    if last and last.action == action and last.version == version and last.account == info.reference:
        return last
    require(not last or last.state in ("DONE","OBSOLETE"), "Resolve the channel's earlier operation first.")
    require(not last or last.account == info.reference, "Account changed. Review the original listing.")
    key = secrets.token_hex(24)
    row = BoardOperation(tenant_id=tenant.id, opening_id=job.id, posting_id=posting.id, channel=posting.channel,
                         action=action, version=version, account=info.reference, operation_key=key, next_at=now(),
                         authorized_by=actor.id if actor else None)
    db.add(row)
    db.flush()
    log(db, tenant.id, actor, "channel", row.id, "CHARGE_AUTHORIZED" if actor else "QUEUED", action)
    return row


@router.post("/openings/{opening_id}/channel")
def request(opening_id: int, data: Command, db: Db, access: Access):
    access.require_hr()
    tenant = lock_company(db, access.tenant.id)
    job = owned(db, Opening, tenant.id, opening_id, True)
    info = connection(tenant.id, data.channel)
    require(info and data.action in info.supported, "No approved connection for this action. Use manual sharing.")
    version = published(db, job)
    require(data.version == version.version, "The approved version changed.")
    posting = next((p for p in channels(db, job) if p.channel == data.channel), None)
    if TARGETS[data.action] == "LIVE":
        site = db.get(CompanySettings, tenant.id)
        require(job.status == "OPEN" and version.visibility == "PUBLIC" and site and site.active
                and version.deadline >= now().date(), "Vacancy unavailable.")
    if data.action == "PUBLISH" and posting and posting.external_url:
        require(False, "Review the manually shared listing first.")
    if not posting and data.action == "PUBLISH":
        posting = Posting(opening_id=job.id, channel=data.channel, tracking_key=secrets.token_urlsafe(24),
                          version=version.version, desired="LIVE", confirmed="UNPUBLISHED")
        db.add(posting)
        db.flush()
    require(posting and posting.confirmed != "MANUAL", "Reconcile the listing first.")
    if data.action != "PUBLISH":
        require(posting.external_id, "No confirmed external identifier.")
    elif posting.external_id:
        require(posting.confirmed == "LIVE" and posting.version == data.version, "Use update or resume.")
    charged = data.action not in info.free
    if charged:
        admin(access)
        require(data.authorize_charge, "This operation requires explicit charge authorization.")
    posting.desired = TARGETS[data.action]
    queue(db, tenant, job, posting, info, data.action, data.version, access.user if charged else None)
    return finish(db)


@router.post("/channels/{operation_id}/retry")
def replay(operation_id: int, db: Db, access: Access):
    admin(access)
    tenant = lock_company(db, access.tenant.id)
    row = owned(db, BoardOperation, tenant.id, operation_id, True)
    require(row.state in ("BLOCKED","REVIEW","DEAD"), "Operation is not awaiting intervention.")
    row.state, row.attempts, row.next_at = "CHECK", 0, now()
    log(db, tenant.id, access.user, "channel", row.id, "RECONCILE_REQUESTED")
    return finish(db)


def worker(db):
    """Claim one operation. A crashed delivery always restarts with a read-only provider check."""
    row = db.scalar(select(BoardOperation).where(BoardOperation.state.in_(PENDING),
        BoardOperation.next_at <= now()).order_by(BoardOperation.next_at).limit(1).with_for_update(skip_locked=True))
    if not row:
        db.rollback()
        return False
    posting = db.get(Posting, row.posting_id)
    job = db.get(Opening, row.opening_id)
    info = connection(row.tenant_id, row.channel)
    tenant = db.get(RecruitmentTenant, row.tenant_id)
    check = row.state in ("CHECK","RUNNING")
    valid = (tenant.enabled and job.tenant_id == tenant.id and posting.opening_id == job.id and
             posting.channel == row.channel and info and info.reference == row.account and
             row.action in info.supported and (row.action in info.free or row.authorized_by))
    if not valid:
        row.state, row.error = "BLOCKED","DISCONNECTED"
        alert(db, tenant.id, "Posting authorization unavailable", [tenant.hr_approver_id])
        finish(db)
        return True
    if not check and obsolete(db, job, row, posting):
        row.state = "OBSOLETE"
        finish(db)
        return True
    row.attempts += 1
    row.state, row.next_at = "RUNNING", now() + timedelta(minutes=5)
    row.lease = secrets.token_hex(16)
    lease, oid, tid = row.lease, row.id, tenant.id
    actor = ADAPTERS[row.channel]
    args = (tid, row.account, row.operation_key, posting.external_id)
    operation, job_id, version = row.action, row.opening_id, row.version
    finish(db)
    try:
        result = actor.reconcile(*args) if check else actor.execute(tid, args[1], operation,
            args[2], job_id, version, args[3])
    except Exception:
        result = Result("UNKNOWN")
    row = owned(db, BoardOperation, tid, oid, True)
    if row.lease != lease or row.state != "RUNNING":
        db.rollback()
        return True
    job = owned(db, Opening, tid, row.opening_id, True)
    posting = found(db.scalar(select(Posting).where(Posting.id == row.posting_id).with_for_update()
                              .execution_options(populate_existing=True)))
    code = result.code if result.code in ("SUCCESS","TEMPORARY","RATE_LIMIT","UNKNOWN","SAFE_RETRY",
        "CREDENTIALS","INVALID","CREDITS","POLICY") else "UNKNOWN"
    row.error = code
    row.correlation = result.correlation
    if code == "SUCCESS" and (result.external_id or posting.external_id):
        if posting.external_id and result.external_id and posting.external_id != result.external_id:
            row.state = "REVIEW"
        else:
            posting.external_id = result.external_id or posting.external_id
            if obsolete(db, job, row, posting):
                row.state = "REVIEW"
            else:
                posting.confirmed, posting.version = TARGETS[row.action], row.version
                row.state, row.error = "DONE", None
    elif code in ("TEMPORARY","RATE_LIMIT","SAFE_RETRY") or (not check and code == "UNKNOWN"):
        row.state = "CHECK" if code == "UNKNOWN" or (check and code != "SAFE_RETRY") else "RETRY"
        if row.attempts >= LIMIT:
            row.state = "DEAD"
        delay = max(result.retry_after, min(3600, 15 * 2**row.attempts) + random.randint(1,10))
        row.next_at = now() + timedelta(seconds=delay)
    else:
        row.state = "REVIEW" if code in ("UNKNOWN","SUCCESS") else "BLOCKED"
    log(db, tid, None, "channel", oid, row.state, code)
    if row.state in ("REVIEW","DEAD","BLOCKED"):
        alert(db, tid, "External vacancy operation needs review")
    finish(db)
    return True


def obsolete(db, job, row, posting):
    if posting.desired != TARGETS[row.action] or posting.version > row.version:
        return True
    if TARGETS[row.action] != "LIVE":
        return False
    version = published(db, job)
    site = db.get(CompanySettings, job.tenant_id)
    return (job.status != "OPEN" or version.version != row.version or version.visibility != "PUBLIC"
            or not site or not site.active or version.deadline < now().date())
