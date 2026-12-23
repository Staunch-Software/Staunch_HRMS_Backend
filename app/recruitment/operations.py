"""Company-scoped dashboards, privacy controls and idempotent scheduled work."""
import json
import logging
from collections import Counter
from datetime import timedelta
from statistics import mean

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import String, cast, delete, func, select

from .storage import read, erase_documents, reconcile
from app.models.email import EmailMessage, STATUS_FAILED, STATUS_QUEUED, STATUS_SENT
from app.services.payroll_engine.pay_group_runner import resolve_pay_profile
from .api import Access, Db
from .common import resolve_email, admin, alert, company_config, finish, lock_company, log, now, owned, require, send, utc
from .files import QUARANTINE, UNAVAILABLE, UNSCANNED, scan
from .models import HiringRequest, Opening, OpeningVersion, RecruitmentTenant
from .prejoin import scoped
from .records import (Activity, Application, Assignment, Candidate, CompanySettings, BoardOperation, Dispatch, Document, ImportBatch, Interview,
                      Offer, Posting, Prejoin, Publication, RateLimit, Submission)

router = APIRouter()


@router.get("/dashboard")
def dashboard(db: Db, access: Access):
    access.require_hr()
    tid = access.tenant.id
    jobs = db.scalars(select(Opening).where(Opening.tenant_id == tid)).all()
    apps = db.scalars(select(Application).where(Application.tenant_id == tid)).all()
    offers = db.scalars(select(Offer).join(Application).where(Application.tenant_id == tid)).all()
    starts = db.execute(scoped(tid)).all()
    pending = [row.employee_id for row, *_ in starts if row.employee_id
               and not resolve_pay_profile(db, row.employee_id, now().date())]
    feedback = db.scalars(select(Assignment).join(Interview).join(Application).where(
        Application.tenant_id == tid, Application.active.is_(True), Application.stage == "INTERVIEW",
        Interview.status == "DONE", Assignment.feedback.is_(None))).all()
    posts = db.execute(select(Posting, Opening).join(Opening).where(Opening.tenant_id == tid)).all()
    publications = db.scalars(select(Publication).join(Opening).where(Opening.tenant_id == tid)).all()
    published = {p.opening_id: p.published_at for p in publications if p.published_at}
    awaiting = db.scalars(select(HiringRequest.id).where(
        HiringRequest.tenant_id == tid, HiringRequest.status == "PENDING")).all()
    converted = {row.offer_id for row, *_ in starts}
    sent = {o.application_id: o for o in sorted(offers, key=lambda item: item.revision)
            if o.sent_at and (o.id in converted or o.status in ("SENT", "ACCEPTED", "DECLINED", "EXPIRED"))}
    accepted = [o for o in sent.values() if o.id in converted or o.status == "ACCEPTED"]
    joined = [app for app in apps if app.stage == "JOINED"]
    hired = [utc(o.responded_at) - utc(app.created_at) for o in accepted for app in apps
             if o.application_id == app.id and o.responded_at]
    filled = [utc(p.closed_at) - utc(p.published_at) for p in publications
              if p.closed_at and p.opening_id in published and any(
                  j.id == p.opening_id and j.filled_count == j.target_count for j in jobs)]
    def days(samples):
        return round(mean(d.total_seconds() for d in samples) / 86400, 1) if samples else None
    mail = db.execute(deliveries(tid).with_only_columns(EmailMessage.status, func.count(), func.min(Dispatch.created_at))
                      .group_by(EmailMessage.status)).all()
    summary = {status: count for status, count, _ in mail}
    oldest = next((at for status, _, at in mail if status == STATUS_QUEUED), None)
    issues = db.scalars(select(BoardOperation).where(BoardOperation.tenant_id == tid,
                        BoardOperation.state.notin_(["DONE", "OBSOLETE"]))).all()
    overdue = [utc(r.next_at) for r in issues if r.state in ("QUEUED", "RETRY", "CHECK", "RUNNING")]
    expired = set(db.scalars(select(Publication.opening_id).join(Opening, Opening.id == Publication.opening_id)
        .join(OpeningVersion, (OpeningVersion.opening_id == Opening.id) &
              (OpeningVersion.version == Publication.approved_version))
        .where(Opening.tenant_id == tid, Opening.status.in_(("OPEN", "CLOSED")),
               OpeningVersion.deadline < now().date())))
    # Reuse the tenant-scoped rows above. The dashboard needs counts, not
    # individual candidate profiles, scorecards or document links.
    from collections import defaultdict
    by_vacancy = defaultdict(Counter)
    for app in apps:
        by_vacancy[app.opening_id][app.stage] += 1
    titles = dict(db.execute(select(Opening.id, OpeningVersion.title).join(
        OpeningVersion, (Opening.id == OpeningVersion.opening_id) &
        (Opening.current_version == OpeningVersion.version)).where(Opening.tenant_id == tid)).all())
    pipeline = [dict(id=j.id, title=titles.get(j.id, j.slug), status=j.status,
                     stages=by_vacancy[j.id], filled=j.filled_count, target=j.target_count)
                for j in sorted(jobs, key=lambda j: (j.status != "OPEN", -j.id))
                if j.status == "OPEN" or j.id in by_vacancy]
    upcoming = db.execute(select(Interview.id, Interview.title, Interview.starts_at, Application.opening_id)
                          .join(Application, Application.id == Interview.application_id)
                          .join(Candidate, Candidate.id == Application.candidate_id)
                          .where(Application.tenant_id == tid, Candidate.tenant_id == tid,
                                 Candidate.erased.is_(False), Application.active.is_(True),
                                 Application.stage == "INTERVIEW", Interview.starts_at >= now(),
                                 Interview.status.in_(("SCHEDULED", "CONFIRMED", "RESCHEDULED")))
                          .order_by(Interview.starts_at, Interview.id).limit(4)).all()
    return dict(metrics={
        "Board operations needing review": sum(r.state in ("DEAD", "BLOCKED", "REVIEW") for r in issues),
        "Board operations pending": len(overdue),
        "Oldest overdue operation (minutes)": max(0, int((now()-min(overdue)).total_seconds()/60)) if overdue else 0,
        "Unconfirmed listings": sum(p.confirmed not in (p.desired, "LINK_ONLY", "MANUAL") for p, _ in posts),
        "Expired vacancies": len(expired),

        "Failed candidate emails": summary.get(STATUS_FAILED, 0),
        "Queued candidate emails": summary.get(STATUS_QUEUED, 0),
        "Oldest queued email (minutes)": max(0, int((now() - utc(oldest)).total_seconds() / 60)) if oldest else 0,
        "Blocked files": db.scalar(select(func.count()).select_from(Document).where(
            Document.tenant_id == tid, Document.status == "BLOCKED")),
        "No-shows": sum(a.stage == "NO_SHOW" for a in apps),
        "Closing channels": sum(p.desired == "CLOSED" and p.confirmed not in ("CLOSED", "LINK_ONLY") for p, _ in posts),
        "Open vacancies": sum(j.status == "OPEN" and j.id not in expired for j in jobs),
        "Positions filled": sum(j.filled_count for j in jobs),
        "Unique applicants": len({a.candidate_id for a in apps}), "Applications": len(apps),
        "Approvals pending": len(awaiting) + sum(bool(p.pending_version) for p in publications)
                             + sum(o.status == "PENDING" for o in offers),
        "Feedback pending": len(feedback), "Pay profiles pending": len(pending),
        "Joining in 7 days": sum(0 <= (r.planned_date - now().date()).days <= 7 and a.active for r, _, a, _ in starts),
        "Acceptance rate (%)": round(100 * len(accepted) / len(sent), 1) if sent else None,
        "Joined per acceptance (%)": round(100 * len(joined) / len(accepted), 1) if accepted else None,
        "Days to hire": days(hired), "Days to fill": days(filled),
        "Files awaiting scan": len(db.scalars(select(Document.id).where(
            Document.tenant_id == tid, Document.status == QUARANTINE)).all()),
        "Files not virus-scanned": len(db.scalars(select(Document.id).where(
            Document.tenant_id == tid, Document.status == UNSCANNED)).all())},
        pipeline=pipeline,
        upcoming=[dict(id=i, title=t, starts_at=utc(at), vacancy=titles.get(job_id))
                  for i, t, at, job_id in upcoming],
        pending=pending, stages=Counter(a.stage for a in apps), sources=Counter(a.first_source for a in apps),
        hires=Counter(a.first_source for a in joined),
        channels=[dict(job=j.slug, channel=p.channel, desired=p.desired, confirmed=p.confirmed,
                       version=p.version, updated=p.updated_at) for p, j in posts])


def deliveries(tid):
    return (select(EmailMessage).select_from(EmailMessage).join(Dispatch, cast(Dispatch.id, String) == EmailMessage.related_id)
            .where(Dispatch.tenant_id == tid, EmailMessage.related_type == "rec_dispatch",
                   EmailMessage.category == "recruitment", EmailMessage.status.in_([STATUS_FAILED, STATUS_QUEUED]),
                   (Dispatch.deadline.is_(None) | (Dispatch.deadline > now()))))


@router.get("/deliveries")
def failed_mail(db: Db, access: Access, offset: int = 0):
    admin(access)
    jobs = deliveries(access.tenant.id).where(EmailMessage.status == STATUS_FAILED)
    return [dict(id=m.id, queued=m.created_at, attempts=m.attempts)
            for m in db.scalars(jobs.order_by(EmailMessage.id).offset(max(0, offset)).limit(50))]


@router.post("/deliveries/{message_id}/retry")
def retry_mail(message_id: int, db: Db, access: Access):
    from app.services.email.outbox import retry
    admin(access)
    tid = lock_company(db, access.tenant.id).id
    message = db.scalar(deliveries(tid).where(EmailMessage.id == message_id,
                        EmailMessage.status == STATUS_FAILED).with_for_update())
    require(message, "Failed delivery unavailable.", 404)
    require(resolve_email(db, message), "The recipient or invitation has changed. Issue a new notification.")
    retry(message)
    log(db, tid, access.user, "delivery", message.id, "RETRY")
    return finish(db)


@router.get("/audit")
def audit(db: Db, access: Access, offset: int = 0):
    from .settings import authorize
    authorize(db, access, "audit")
    return [dict(id=e.id, at=e.created_at, user=e.actor_id, record=e.kind, ref=e.object_id, action=e.action)
            for e in db.scalars(select(Activity).where(Activity.tenant_id == access.tenant.id)
            .order_by(Activity.id.desc()).offset(max(0, offset)).limit(100))]


class Hold(BaseModel):
    hold: bool
    reason: str


@router.post("/candidates/{candidate_id}/hold")
def retention_hold(candidate_id: int, data: Hold, db: Db, access: Access):
    admin(access)
    tenant = lock_company(db, access.tenant.id)
    person = owned(db, Candidate, tenant.id, candidate_id, True)
    require(not person.erased and 0 < len(data.reason.strip()) <= 500, "Include the policy reason.", 422)
    person.hold = data.hold
    log(db, tenant.id, access.user, "candidate", person.id, "HOLD" if data.hold else "RELEASED", data.reason)
    return finish(db)


def erase(db, person, cutoff):
    apps = db.scalars(select(Application).where(Application.candidate_id == person.id)).all()
    events = db.scalars(select(Submission).where(Submission.candidate_id == person.id)).all()
    if person.hold or person.erased or any(a.active or a.stage == "JOINED" for a in apps):
        return False
    # Preserve uncertain identity matches for HR review and legal holds.
    from .intake import Entry, keys
    for pending in db.scalars(select(Submission).where(Submission.tenant_id == person.tenant_id,
                              Submission.status == "REVIEW")):
        identity = keys(person.tenant_id, Entry.model_validate(json.loads(pending.payload)["person"]))
        if any(value and value == getattr(person, key) for key, value in identity.items()):
            return False
    if any(utc(r.updated_at) >= cutoff for r in [person, *apps, *events]):
        return False
    def scrub(kind, ids):
        for item in db.scalars(select(Activity).where(Activity.tenant_id == person.tenant_id,
                               Activity.kind == kind, Activity.object_id.in_(ids))):
            item.reason = None
    scrub("candidate", [person.id])
    scrub("application", [a.id for a in apps])
    scrub("submission", [s.id for s in events])
    file_ids = list(db.scalars(select(Document.id).where(Document.submission_id.in_([s.id for s in events]))))
    scrub("file", file_ids)
    for app in apps:
        for meeting in db.scalars(select(Interview).where(Interview.application_id == app.id)):
            meeting.location = meeting.title = "Removed"
            scrub("interview", [meeting.id])
            for assignment in db.scalars(select(Assignment).where(Assignment.interview_id == meeting.id)):
                assignment.feedback = assignment.revisions = None
        for offer in db.scalars(select(Offer).where(Offer.application_id == app.id)):
            offer.snapshot, offer.letter = '{"title":"Removed"}', None
            scrub("offer", [offer.id])
            row = db.scalar(select(Prejoin).where(Prejoin.offer_id == offer.id))
            if row:
                scrub("prejoin", [row.id])
                row.draft = row.reviews = "{}"
                row.email_key = ""
                scrub("file", db.scalars(select(Document.id).where(Document.prejoin_id == row.id)).all())
                erase_documents(db, Document.prejoin_id == row.id, Document.employee_id.is_(None))
    for event in events:
        event.payload = "{}"
        scrub("submission", [event.id])
        erase_documents(db, Document.submission_id == event.id)
    db.execute(delete(Dispatch).where(Dispatch.candidate_id == person.id))
    person.name, person.details, person.erased = "Removed", "{}", True
    person.mobile = person.email = person.mobile_key = person.email_key = None
    log(db, person.tenant_id, None, "candidate", person.id, "ANONYMIZED")
    return True


def maintain(db, tenant_id):
    tenant = lock_company(db, tenant_id)
    today = now().date()
    from .vacancies import stop, stop_postings
    from .common import published
    for job in db.scalars(select(Opening).where(Opening.tenant_id == tenant_id,
                          Opening.status == "OPEN").with_for_update()):
        version = published(db, job)
        remaining = (version.deadline - today).days
        prefix = f"deadline:{tenant_id}:{job.id}:{version.version}:"
        if 0 <= remaining <= 3 and not db.scalar(select(Activity.id).where(Activity.event_key == prefix+"warn")):
            log(db, tenant_id, None, "opening", job.id, "EXPIRING", key=prefix+"warn")
            alert(db, tenant_id, "A vacancy reaches its application deadline within three days")
        if remaining < 0:
            # Existing applicants may finish hiring after the application deadline.
            if not db.scalar(select(Application.id).where(Application.opening_id == job.id,
                             Application.active.is_(True))):
                stop(db, job, "CLOSED")
                log(db, tenant_id, None, "opening", job.id, "EXPIRED")
            elif not db.scalar(select(Activity.id).where(Activity.event_key == prefix+"closed")):
                stop_postings(db, job, db.get(Publication, job.id), "CLOSED")
                log(db, tenant_id, None, "opening", job.id, "APPLICATIONS_CLOSED", key=prefix+"closed")
                alert(db, tenant_id, "Applications closed at the deadline. Review outstanding candidates.")
    def once(kind, key, action):
        event = f"{tenant_id}:{kind}:{key}:{action}:{today}"
        if db.scalar(select(Activity.id).where(Activity.event_key == event)):
            return False
        log(db, tenant_id, None, kind, key, action, key=event)
        return True
    for offer in db.scalars(select(Offer).join(Application).where(Application.tenant_id == tenant_id,
                            Offer.status.in_(["DRAFT", "SENT", "PENDING", "APPROVED"]), Offer.expires_on < today)):
        offer.status = "EXPIRED"
        log(db, tenant.id, None, "offer", offer.id, "EXPIRED")
        alert(db, tenant.id, "An offer has expired", [offer.maker_id])
    for offer in db.scalars(select(Offer).join(Application).where(
            Application.tenant_id == tenant_id, Application.active.is_(True), Offer.status == "SENT",
            Offer.expires_on.between(today, today + timedelta(days=1)))):
        if once("offer", offer.id, "EXPIRY_REMINDER"):
            alert(db, tenant_id, "A sent offer expires within one day", [offer.maker_id])
    for row, offer, app, person in db.execute(scoped(tenant_id)):
        if (app.active and row.status in ("INVITED", "DRAFT", "RETURNED") and row.token_hash
                and row.expires_at and utc(row.expires_at) > now() and 0 <= (row.planned_date - today).days <= 3):
            if once("prejoin", row.id, "JOIN_REMINDER"):
                alert(db, tenant_id, "Joining details outstanding", [app.owner_id])
                send(db, tenant_id, person, "Joining reminder", "Please complete your pre-joining details.",
                     deadline=now() + timedelta(days=1), guard=[row.id, row.token_hash, None])
    for a in db.scalars(select(Assignment).join(Interview).join(Application).where(Application.tenant_id == tenant_id,
            Interview.status == "DONE", select(Activity.id).where(
                Activity.tenant_id == tenant_id, Activity.kind == "interview",
                Activity.object_id == Interview.id, Activity.action == "DONE",
                Activity.created_at <= now() - timedelta(hours=24)).exists(),
            Application.active.is_(True), Assignment.feedback.is_(None))):
        reminder = f"FEEDBACK_REMINDER_{a.user_id}"
        if not db.scalar(select(Activity.id).where(Activity.tenant_id == tenant_id,
                Activity.kind == "interview", Activity.object_id == a.interview_id, Activity.action == reminder)):
            log(db, tenant_id, None, "interview", a.interview_id, reminder,
                key=f"{tenant_id}:interview:{a.interview_id}:{reminder}")
            alert(db, tenant_id, "Interview feedback pending", [a.user_id])
    days = company_config(db, tenant_id).retention_days
    if days:
        cutoff = now() - timedelta(days=days)
        for person in db.scalars(select(Candidate).where(Candidate.tenant_id == tenant_id,
                                 Candidate.erased.is_(False), Candidate.hold.is_(False), Candidate.updated_at < cutoff)):
            erase(db, person, cutoff)
        for event in db.scalars(select(Submission).where(Submission.tenant_id == tenant_id,
                                Submission.candidate_id.is_(None), Submission.status == "DISMISSED",
                                Submission.updated_at < cutoff)):
            event.payload = "{}"
            erase_documents(db, Document.submission_id == event.id)
    db.execute(delete(ImportBatch).where(ImportBatch.tenant_id == tenant_id, ImportBatch.expires_at < now()))
    sent = select(EmailMessage.related_id).where(EmailMessage.related_type == "rec_dispatch",
                                                EmailMessage.status == STATUS_SENT)
    db.execute(delete(Dispatch).where(Dispatch.tenant_id == tenant_id,
               (Dispatch.deadline < now()) | cast(Dispatch.id, String).in_(sent))
               .execution_options(synchronize_session=False))
    finish(db)


def renew_domain(db, tid):
    from .sites import verify_txt
    site = db.get(CompanySettings, tid)
    if (not site or not site.active or not site.domain or not site.domain_nonce or not site.verified_until
            or not now() < utc(site.verified_until) <= now() + timedelta(days=3)):
        return
    host, nonce = site.domain, site.domain_nonce
    db.rollback()
    # Do the DNS lookup before obtaining the tenant lock.
    valid = verify_txt(host, nonce)
    tenant = lock_company(db, tid)
    site = db.get(CompanySettings, tid, populate_existing=True)
    if site and (site.domain, site.domain_nonce) == (host, nonce) and site.verified_until:
        if valid:
            site.verified_until = now() + timedelta(days=7)
            log(db, tid, None, "domain", tid, "DOMAIN_RENEWED")
        else:
            key = f"{tid}:domain:warning:{now().date()}"
            if not db.scalar(select(Activity.id).where(Activity.event_key == key)):
                log(db, tid, None, "domain", tid, "DOMAIN_CHECK_FAILED", key=key)
                alert(db, tid, "Careers domain verification expires soon", [tenant.hr_approver_id])
    finish(db)


def rescan(db, tid):
    """Scans held files, and files accepted unscanned once ClamAV is running."""
    pending = (QUARANTINE, UNSCANNED)
    ids = db.scalars(select(Document.id).where(Document.tenant_id == tid,
                     Document.status.in_(pending)).order_by(Document.updated_at, Document.id).limit(100)).all()
    failures = 0
    for doc_id in ids:
        doc = db.scalar(select(Document).where(Document.id == doc_id, Document.tenant_id == tid,
                        Document.status.in_(pending)).with_for_update(skip_locked=True))
        if doc:
            result = scan(read(doc))
            if result == UNAVAILABLE:
                failures += 1
                if failures >= 3:
                    break
                continue
            doc.status = result
            doc.updated_at = now()
            if doc.status == QUARANTINE:
                failures += 1
            else:
                log(db, tid, None, "file", doc.id, doc.status)
                if doc.status == "BLOCKED":
                    alert(db, tid, "A recruitment upload failed security scanning")
        finish(db)
        if failures >= 3:
            break


def run(*, maintenance=True, deliveries=True):
    from app.core.db import SessionLocal
    from .channels import worker
    from .events import reconcile_postings, sync_signals
    failed = False
    with SessionLocal() as db:
        if deliveries:
            try:
                for _ in range(100):
                    if not worker(db):
                        break
            except Exception as exc:
                db.rollback()
                failed = True
                logging.getLogger(__name__).error("Recruitment queue failed (%s)", type(exc).__name__)
        if maintenance:
            db.execute(delete(RateLimit).where(RateLimit.started < now() - timedelta(days=1)))
            finish(db)
        tenants = db.scalars(select(RecruitmentTenant.id).where(RecruitmentTenant.enabled.is_(True))).all()
        for tid in tenants:
            for enabled, job in ((maintenance, maintain), (maintenance, reconcile), (maintenance, renew_domain), (deliveries, rescan),
                                 (maintenance, reconcile_postings), (deliveries, sync_signals)):
                if enabled:
                    try:
                        job(db, tid)
                    except Exception as exc:
                        db.rollback()
                        failed = True
                        logging.getLogger(__name__).error("Recruitment %s failed for tenant %s (%s)",
                                                          job.__name__, tid, type(exc).__name__)
    if failed:
        raise RuntimeError("Recruitment worker had failures. Check the worker log.")


if __name__ == "__main__":
    # External scheduling: one run for every customer with Recruitment on.
    from app.recruitment.scheduler import tick_all_customers
    tick_all_customers(daily=True)
    tick_all_customers(daily=False)
