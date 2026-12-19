import secrets
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy import select

from app.core import tenancy
from app.core.config import settings

from .api import Access, Db
from .common import alert, finish, log, now, owned, published, require
from .models import HiringRequestVersion, Opening, OpeningVersion
from .records import CompanySettings, FormVersion, Posting, Publication
from .schemas import Headcount, Label, OpeningValues, OptionalText
from .service import allocation, find_request

router = APIRouter()


class Question(BaseModel):
    label: Label
    type: Literal["text", "number", "boolean"] = "text"
    required: bool = False


class Edit(OpeningValues):
    revision: int
    target_count: Headcount | None = None
    questions: list[Question] = Field(default_factory=list, max_length=25)


class Change(BaseModel):
    revision: int
    action: Literal["SUBMIT", "APPROVE", "REJECT", "OPEN", "PAUSE", "CLOSE", "REOPEN", "ARCHIVE", "CANCEL"]
    reason: OptionalText = ""


class Share(BaseModel):
    channel: Literal["LINKEDIN", "NAUKRI"]
    action: Literal["LINK", "RECORD", "CONFIRM_CLOSED"]
    url: HttpUrl | None = None


def publication(db, job):
    row = db.get(Publication, job.id)
    if row is None:
        row = Publication(opening_id=job.id, maker_id=job.assigned_recruiter_id, revision=1)
        db.add(row)
    return row


def channels(db, job):
    return db.scalars(select(Posting).where(Posting.opening_id == job.id)).all()


def channel_read(row, tenant, job):
    path = f"/careers/{tenant.slug}/{job.slug}?source={row.tracking_key}"
    return dict(channel=row.channel, desired=row.desired, confirmed=row.confirmed, version=row.version,
                updated=row.updated_at, external_id=row.external_id, url=row.external_url, share_url=tenancy.candidate_base_url().rstrip("/") + path)


@router.get("/openings/{opening_id}/publication")
def details(opening_id: int, db: Db, access: Access):
    access.require_hr()
    job = owned(db, Opening, access.tenant.id, opening_id)
    pub = db.get(Publication, job.id)
    form = db.get(FormVersion, (job.id, job.current_version))
    approved_job = db.get(OpeningVersion, (job.id, pub.approved_version)) if pub and pub.approved_version else None
    draft = db.get(OpeningVersion, (job.id, job.current_version))
    return dict(proposed_count=draft.target_count or job.target_count,
                spend=pub.confirmed_spend if pub else None,
                public_copy=(dict(title=approved_job.title, description=approved_job.description,
                                  city=approved_job.city, deadline=approved_job.deadline, currency=approved_job.currency)
                             if approved_job else None),
                revision=pub.revision if pub else 1, approved=pub.approved_version if pub else None,
                pending=pub.pending_version if pub else None, maker=pub.maker_id if pub else job.assigned_recruiter_id,
                questions=form.questions if form else [], reason=form.reason if form else None,
                postings=[channel_read(p, access.tenant, job) for p in channels(db, job)])


def capacity(db, access, job, pub, proposed, salary):
    # Serialize with all draft allocations. Recheck on approval as other jobs may change.
    request = find_request(db, access, job.request_id)
    request = find_request(db, access, request.id, request.version)
    snapshot = db.get(HiringRequestVersion, (request.id, request.approved_revision or job.request_revision))
    current = db.get(OpeningVersion, (job.id, job.current_version))
    count, used = allocation(db, request)
    live_max = published(db, job).salary_max if pub.approved_version else 0
    remaining = used - max(current.salary_max, live_max) * job.target_count
    require(proposed >= job.target_count, "Cannot reduce previously allocated positions.")
    require(count - job.target_count + proposed <= snapshot.headcount,
            "Approve the hiring request increase before allocating these positions.")
    require(remaining + max(salary, live_max) * proposed <= snapshot.annual_budget,
            "The revision exceeds the approved budget.")
    request.version += 1
    return snapshot


@router.put("/openings/{opening_id}/version")
def edit(opening_id: int, data: Edit, db: Db, access: Access):
    access.require_hr()
    job = owned(db, Opening, access.tenant.id, opening_id, True)
    pub = publication(db, job)
    require(pub.revision == data.revision and not pub.pending_version and job.status in
            ("DRAFT", "APPROVED", "OPEN", "PAUSED"), "Refresh the vacancy or finish the pending review.")
    data.target_count = data.target_count or job.target_count
    snapshot = capacity(db, access, job, pub, data.target_count, data.salary_max)
    require(snapshot.salary_min <= data.salary_min <= data.salary_max <= snapshot.salary_max
            and data.employment_type == snapshot.employment_type, "Outside approved hiring terms.")
    require(data.deadline >= now().date(), "Choose a current deadline.", 422)
    require(len({q.label for q in data.questions}) == len(data.questions), "Duplicate question.", 422)
    job.current_version += 1
    db.add(OpeningVersion(opening_id=job.id, version=job.current_version, currency=snapshot.currency,
                          **data.model_dump(exclude={"revision", "questions"})))
    db.flush()
    db.add(FormVersion(opening_id=job.id, version=job.current_version,
                       questions=[q.model_dump() for q in data.questions]))
    pub.maker_id = access.user.id
    pub.revision += 1
    log(db, job.tenant_id, access.user, "opening", job.id, "REVISED", str(job.current_version))
    return finish(db)


def stop(db, job, status):
    job.status = status
    pub = db.get(Publication, job.id)
    pub.revision += 1
    pub.pending_version = None
    if status != "PAUSED":
        pub.closed_at = now()
    stop_postings(db, job, pub, status)


def stop_postings(db, job, pub, status):
    for posting in channels(db, job):
        posting.desired = "PAUSED" if status == "PAUSED" else "CLOSED"
        if posting.external_id:
            from .channels import connection, queue
            from .records import BoardOperation
            info = connection(job.tenant_id, posting.channel)
            action = "PAUSE" if status == "PAUSED" else "CLOSE"
            previous = db.scalar(select(BoardOperation).where(BoardOperation.posting_id == posting.id)
                                 .order_by(BoardOperation.id.desc()).limit(1))
            if (info and action in info.supported and action in info.free and previous
                    and previous.state == "DONE" and previous.account == info.reference):
                from .models import RecruitmentTenant
                queue(db, db.get(RecruitmentTenant, job.tenant_id), job, posting, info,
                      action, pub.approved_version)
            else:
                alert(db, job.tenant_id, "A job board closure requires review")
        if posting.channel == "CAREERS" or posting.confirmed == "LINK_ONLY":
            posting.confirmed = posting.desired


def activate(db, job, pub):
    version = published(db, job)
    require(version.deadline >= now().date() and job.filled_count < job.target_count,
            "Check the vacancy deadline and remaining headcount.")
    site = db.get(CompanySettings, job.tenant_id)
    if version.visibility == "PUBLIC":
        require(site and site.active, "Activate the careers site before publishing.")
    job.status = "OPEN"
    pub.published_at = pub.published_at or now()
    pub.closed_at = None
    postings = channels(db, job)
    careers = next((p for p in postings if p.channel == "CAREERS"), None)
    if version.visibility == "PUBLIC" and not careers:
        careers = Posting(opening_id=job.id, channel="CAREERS", tracking_key=secrets.token_urlsafe(24))
        db.add(careers)
    if careers:
        careers.desired = careers.confirmed = "LIVE" if version.visibility == "PUBLIC" else "CLOSED"
        careers.version = version.version
    for posting in postings:
        if posting.channel != "CAREERS":
            posting.desired = "LIVE" if version.visibility == "PUBLIC" else "CLOSED"
            if not posting.external_id:
                if posting.confirmed == "MANUAL" and (posting.version != version.version or posting.desired != "LIVE"):
                    alert(db, job.tenant_id, "A manually shared listing needs review")
                if posting.confirmed == "LINK_ONLY" and posting.desired == "CLOSED":
                    posting.confirmed = "CLOSED"
                continue
            from .channels import connection, queue
            from .records import BoardOperation
            from .models import RecruitmentTenant
            if posting.desired == "CLOSED":
                action = "CLOSE"
            elif posting.confirmed == "PAUSED" and posting.version == version.version:
                action = "RESUME"
            elif posting.confirmed == "LIVE" and posting.version != version.version:
                action = "UPDATE"
            elif posting.confirmed == "LIVE":
                continue
            else:
                alert(db, job.tenant_id, "Review the original listing before republishing")
                continue
            info = connection(job.tenant_id, posting.channel)
            previous = db.scalar(select(BoardOperation).where(BoardOperation.posting_id == posting.id)
                                 .order_by(BoardOperation.id.desc()).limit(1))
            if (info and action in info.supported and action in info.free and previous
                    and previous.state == "DONE" and previous.account == info.reference):
                queue(db, db.get(RecruitmentTenant, job.tenant_id), job, posting, info, action, version.version)
            else:
                alert(db, job.tenant_id, "A board update needs authorization or a replacement listing")


@router.post("/openings/{opening_id}/lifecycle")
def change(opening_id: int, data: Change, db: Db, access: Access):
    access.require_hr()
    job = owned(db, Opening, access.tenant.id, opening_id, True)
    pub = publication(db, job)
    require(data.revision == pub.revision, "Vacancy changed. Refresh and try again.")
    action = data.action
    if action == "SUBMIT":
        require(job.status in ("OPEN", "DRAFT", "APPROVED", "PAUSED") and not pub.pending_version
                and job.current_version != pub.approved_version, "Create a new revision first.")
        form = db.get(FormVersion, (job.id, job.current_version))
        require(not form or not form.decision, "Revise the rejected vacancy before submitting.")
        if not form:
            db.add(FormVersion(opening_id=job.id, version=job.current_version, questions=[]))
        pub.pending_version = job.current_version
        pub.approver_id = access.tenant.hr_approver_id
        require(pub.maker_id != pub.approver_id, "Assign an independent recruiter to prepare the vacancy.")
        if not pub.approved_version:
            job.status = "PENDING"
        alert(db, job.tenant_id, "Vacancy approval required", [pub.approver_id])
    elif action in ("APPROVE", "REJECT"):
        require(pub.pending_version == job.current_version, "This revision is not awaiting approval.")
        require(pub.approver_id == access.user.id and pub.maker_id != access.user.id, "Assigned approver required.", 403)
        form = db.get(FormVersion, (job.id, job.current_version))
        form.decision, form.reason, form.decided_by = action, data.reason, access.user.id
        pub.pending_version = None
        if action == "APPROVE":
            require(job.status in ("OPEN", "APPROVED", "PENDING", "PAUSED"), "Vacancy is no longer available.")
            draft = db.get(OpeningVersion, (job.id, job.current_version))
            proposed = draft.target_count or job.target_count
            snapshot = capacity(db, access, job, pub, proposed, draft.salary_max)
            job.target_count, job.request_revision = proposed, snapshot.revision
            pub.approved_version = job.current_version
            if job.status == "OPEN":
                activate(db, job, pub)
            elif job.status != "PAUSED":
                job.status = "APPROVED"
        else:
            require(data.reason, "Provide a rejection reason.", 422)
            if not pub.approved_version:
                job.status = "REJECTED"
        alert(db, job.tenant_id, "Vacancy review completed", [pub.maker_id])
    elif action == "CANCEL":
        require(data.reason.strip() and job.status in ("DRAFT", "PENDING", "APPROVED"),
                "Only an unpublished vacancy can be cancelled with a reason.")
        if pub.pending_version:
            form = db.get(FormVersion, (job.id, pub.pending_version))
            form.decision, form.reason, form.decided_by = action, data.reason, access.user.id
            pub.pending_version = None
        job.status = "CANCELLED"
    elif action == "REOPEN" and job.status in ("REJECTED", "CANCELLED"):
        require(access.user.id == access.tenant.hr_approver_id, "Assigned HR approver required.", 403)
        require(data.reason.strip(), "Record a reason to reopen.", 422)
        job.status = "APPROVED" if pub.approved_version else "DRAFT"
    elif action in ("OPEN", "REOPEN"):
        allowed = ("APPROVED",) if action == "OPEN" else ("PAUSED", "CLOSED")
        require(job.status in allowed and not pub.pending_version, "This vacancy cannot be opened.")
        activate(db, job, pub)
    elif action == "ARCHIVE":
        require(job.status in ("FILLED", "CLOSED") and all(p.confirmed == "CLOSED" for p in channels(db, job)),
                "Confirm closure on every channel first.")
        job.status = "ARCHIVED"
    else:
        require(data.reason and (job.status == "OPEN" or (action == "CLOSE" and job.status == "PAUSED")),
                "Check the status and provide a reason.")
        stop(db, job, "PAUSED" if action == "PAUSE" else "CLOSED")
    pub.revision += 1
    log(db, job.tenant_id, access.user, "opening", job.id, action, data.reason)
    return finish(db)


@router.post("/openings/{opening_id}/share")
def share(opening_id: int, data: Share, db: Db, access: Access):
    access.require_hr()
    job = owned(db, Opening, access.tenant.id, opening_id, True)
    posting = next((p for p in channels(db, job) if p.channel == data.channel), None)
    from .records import BoardOperation
    if posting:
        require(not db.scalar(select(BoardOperation.id).where(BoardOperation.posting_id == posting.id)),
                "Resolve connected operations through the channel dashboard.")
    require(not posting or not posting.external_id, "Reconcile through the connected provider.")
    if data.action == "CONFIRM_CLOSED":
        require(posting and posting.desired != "LIVE", "There is no pending closure.")
        posting.confirmed = "CLOSED"
    else:
        from .common import available
        version = available(db, job)
        site = db.get(CompanySettings, job.tenant_id)
        require(version.visibility == "PUBLIC" and site and site.active, "Enable public applications first.")
        if not posting:
            posting = Posting(opening_id=job.id, channel=data.channel, tracking_key=secrets.token_urlsafe(24),
                              confirmed="LINK_ONLY", version=version.version)
            db.add(posting)
        posting.desired = "LIVE"
        if data.action == "RECORD":
            host = "linkedin.com" if data.channel == "LINKEDIN" else "naukri.com"
            require(data.url and data.url.scheme == "https" and
                    (data.url.host == host or data.url.host.endswith("." + host)), "Enter the board listing URL.", 422)
            posting.external_url = str(data.url)
            posting.confirmed = "MANUAL"
            posting.version = version.version
    log(db, job.tenant_id, access.user, "opening", job.id, data.action, data.channel)
    finish(db)
    return channel_read(posting, access.tenant, job)
