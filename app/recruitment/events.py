"""Provider-neutral ingress and status delivery. No board verifier is installed by default."""
import json
from io import BytesIO
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, UploadFile
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers

from .api import Db
from .channels import ADAPTERS, LIMIT, connection
from .common import alert, available, company_config, finish, keyed, lock_company, log, now, require
from .files import DOCX, PDF, limit, upload
from .intake import Entry, ingest
from .models import Opening
from .public_routes import PublicRoute
from .records import Activity, Application, BoardOperation, CompanySettings, Posting, Submission
from .schemas import Label

public = APIRouter(prefix="/public/recruitment/events", route_class=PublicRoute)
MAX_REQUEST = 15 * 1024 * 1024


class VerifiedApplication(BaseModel):
    """Only a trusted adapter may produce this object after authenticating the original request."""
    model_config = ConfigDict(extra="forbid")
    tenant_id: int = Field(gt=0)
    account: Label
    external_job: Label
    external_application: Label
    submitted_at: AwareDatetime
    privacy_evidence: Label
    name: Label
    email: str = ""
    mobile: str = ""
    experience: float | None = None
    answers: dict[str, str] = Field(default_factory=dict, max_length=100)
    resume: bytes | None = None
    mime: str | None = None
    status_consent: bool = False


def accept(db, channel, adapter, headers, body):
    # Account and employer binding must come from the verifier's validated connection.
    try:
        event = adapter.verify_application(headers, body)
    except Exception:
        event = None
    require(isinstance(event, VerifiedApplication), "Unverified application.", 403)
    tenant = lock_company(db, event.tenant_id)
    info = connection(tenant.id, channel)
    require(info and info.reference == event.account and "APPLY" in info.supported,
            "Application delivery unavailable.", 403)
    key = keyed(json.dumps([tenant.id, channel, info.reference, event.external_job, event.external_application]))
    old = db.scalar(select(Submission.id).where(Submission.tenant_id == tenant.id, Submission.operation_key == key))
    if old:
        return {"received": True}
    postings = db.execute(select(Posting, Opening).join(Opening).where(
        Opening.tenant_id == tenant.id, Posting.channel == channel, Posting.external_id == event.external_job
    ).with_for_update()).all()

    def quarantine(reason):
        token = "quarantine:" + key
        if not db.scalar(select(Activity.id).where(Activity.tenant_id == tenant.id, Activity.event_key == token)):
            log(db, tenant.id, None, "inbound", 0, "QUARANTINED", channel + " · " + reason, key=token)
            alert(db, tenant.id, "An incoming application requires reconciliation", [tenant.hr_approver_id])
            finish(db)
        # Never store unmapped applicant details. The provider must replay after correction.
        raise HTTPException(409, "Application requires reconciliation.")

    if len(postings) != 1:
        quarantine("UNKNOWN_POSTING")
    posting, job = postings[0]
    last = db.scalar(select(BoardOperation).where(BoardOperation.posting_id == posting.id,
                     BoardOperation.tenant_id == tenant.id, BoardOperation.channel == channel,
                     BoardOperation.state == "DONE").order_by(BoardOperation.id.desc()).limit(1))
    site = db.get(CompanySettings, tenant.id)
    if not last or last.account != info.reference:
        quarantine("ACCOUNT_MISMATCH")
    if not site or not site.active or posting.desired != "LIVE" or posting.confirmed != "LIVE":
        quarantine("INACTIVE")
    try:
        version = available(db, job)
        person = Entry(name=event.name, email=event.email, mobile=event.mobile, experience=event.experience,
                       opening_id=job.id, source=channel)
    except (HTTPException, ValidationError):
        quarantine("UNAVAILABLE_OR_INVALID")
    if version.visibility != "PUBLIC" or version.version != posting.version:
        quarantine("VERSION_MISMATCH")
    extra = dict(answers=event.answers, submitted_at=event.submitted_at.isoformat(), evidence=event.privacy_evidence)
    receipt = ingest(db, tenant, None, person, key, channel, company_config(db, tenant.id), extra=extra)
    payload = json.loads(receipt.payload)
    payload["provider"] = dict(reference=event.external_application, posting=posting.id,
                               account=keyed(event.account), consent=event.status_consent)
    receipt.payload = json.dumps(payload)
    if event.resume is not None:
        if event.mime not in (PDF, DOCX):
            db.rollback()
            lock_company(db, event.tenant_id)
            quarantine("INVALID_FILE")
        try:
            upload(db, UploadFile(BytesIO(event.resume), headers=Headers({"content-type": event.mime})),
                   tenant.id, "Resume", submission_id=receipt.id)
        except HTTPException:
            db.rollback()
            lock_company(db, event.tenant_id)
            quarantine("INVALID_FILE")
    finish(db)
    return {"received": True}


@public.post("/{channel}")
async def callback(channel: Literal["LINKEDIN", "NAUKRI"], request: Request, db: Db):
    adapter = ADAPTERS.get(channel)
    require(callable(getattr(adapter, "verify_application", None)), "Delivery unavailable.", 404)
    await run_in_threadpool(limit, db, "callback:" + request.client.host, 120, 60)
    body = bytearray()
    async for part in request.stream():
        require(len(body) + len(part) <= MAX_REQUEST, "Request too large.", 413)
        body.extend(part)
    return await run_in_threadpool(accept, db, channel, adapter, request.headers, bytes(body))


def sync_signals(db, tid):
    """Reconcile latest committed stage. Only an explicitly permitted, free, idempotent signal may leave."""
    for channel, adapter in tuple(ADAPTERS.items()):
        info = connection(tid, channel)
        if not info or "STATUS" not in info.supported.intersection(info.free):
            continue
        signals = getattr(adapter, "signals", None)
        if not signals or not callable(getattr(adapter, "send_status", None)):
            continue
        ids = db.scalars(select(Submission.id).join(Application, Application.id == Submission.application_id)
            .where(Submission.tenant_id == tid, Submission.channel == channel, Application.tenant_id == tid,
                   Application.stage.in_(signals.keys()))).all()
        for sid in ids:
            sub = db.scalar(select(Submission).where(Submission.id == sid, Submission.tenant_id == tid)
                            .with_for_update(skip_locked=True).execution_options(populate_existing=True))
            if not sub:
                db.rollback()
                continue
            app = db.get(Application, sub.application_id) if sub.application_id else None
            data = json.loads(sub.payload)
            provider = data.get("provider", {})
            signal = signals.get(app.stage) if app else None
            if (not signal or not provider.get("consent") or provider["account"] != keyed(info.reference)
                    or app.tenant_id != tid or app.candidate_id != sub.candidate_id):
                db.rollback()
                continue
            token = keyed(json.dumps([sub.operation_key, app.id, app.version, signal]))
            delivery = provider.get("delivery", {})
            if delivery.get("key") == token:
                if delivery.get("state") in ("SENT", "BLOCKED", "DEAD") or delivery["after"] > now().timestamp():
                    db.rollback()
                    continue
            else:
                delivery = dict(key=token, attempts=0)
            if delivery["attempts"] >= LIMIT:
                delivery["state"] = "DEAD"
                sub.payload = json.dumps(data)
                alert(db, tid, "A job board status update requires review")
                finish(db)
                continue
            delivery.update(state="SENDING", after=now().timestamp()+300, attempts=delivery["attempts"]+1)
            provider["delivery"] = delivery
            sub.payload = json.dumps(data)
            finish(db)
            try:
                result = adapter.send_status(tid, info.reference, provider["reference"], signal, token)
                code, wait = result.code, max(int(result.retry_after), 15 * 2 ** delivery["attempts"])
            except Exception:
                code, wait = "UNKNOWN", 300
            current = db.scalar(select(Submission).where(Submission.id == sid, Submission.tenant_id == tid)
                                .with_for_update().execution_options(populate_existing=True))
            updated = json.loads(current.payload) if current else {}
            if updated.get("provider", {}).get("delivery") != delivery:
                db.rollback()
                continue
            if code == "SUCCESS":
                state = "SENT"
            elif code in ("TEMPORARY", "RATE_LIMIT", "SAFE_RETRY"):
                state = "RETRY" if delivery["attempts"] < LIMIT else "DEAD"
            else:
                state = "BLOCKED"
            updated["provider"]["delivery"].update(state=state, after=now().timestamp()+wait)
            current.payload = json.dumps(updated)
            log(db, tid, None, "submission", sid, "STATUS_" + state)
            if state in ("DEAD", "BLOCKED"):
                alert(db, tid, "A job board status update requires review")
            finish(db)


def reconcile_postings(db, tid):
    """Ask certified adapters for a read-only check. Never republish or charge on a mismatch."""
    for channel, adapter in tuple(ADAPTERS.items()):
        info = connection(tid, channel)
        if not info or "RECONCILE" not in info.supported.intersection(info.free):
            continue
        ids = db.scalars(select(Posting.id).join(Opening).where(Opening.tenant_id == tid,
            Posting.channel == channel, Posting.external_id.is_not(None))).all()
        for pid in ids:
            last = db.scalar(select(BoardOperation).where(BoardOperation.tenant_id == tid,
                    BoardOperation.posting_id == pid).order_by(BoardOperation.id.desc()).limit(1))
            posting = db.get(Posting, pid)
            if not last or last.state != "DONE" or last.account != info.reference or not posting:
                continue
            oid, external, key = last.id, posting.external_id, last.operation_key
            db.rollback()
            try:
                result = adapter.reconcile(tid, info.reference, key, external)
                if result.code == "SUCCESS" and result.external_id == external:
                    continue
            except Exception:
                pass
            lock_company(db, tid)
            current = db.scalar(select(BoardOperation).where(BoardOperation.tenant_id == tid,
                BoardOperation.posting_id == pid).order_by(BoardOperation.id.desc()).limit(1)
                .with_for_update().execution_options(populate_existing=True))
            if current and current.id == oid and current.state == "DONE":
                current.state, current.error = "REVIEW", "RECONCILE"
                db.get(Posting, pid).confirmed = "UNKNOWN"
                log(db, tid, None, "channel", oid, "RECONCILE_REQUIRED")
                alert(db, tid, "An external job listing needs reconciliation")
            finish(db)
