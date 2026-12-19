"""Published revisions only. Public callers never supply internal tenant identifiers."""
import math
import re
from urllib.parse import urlsplit
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from app.core import tenancy

from .public_routes import PublicRoute
from .api import Db
from .common import company_config, digest, finish, found, lock_company, now, require, send, utc
from . import captcha
from .files import allowed as within_limit, limit, upload
from .intake import Entry, Person, ingest
from .models import Opening, OpeningVersion, RecruitmentTenant
from .records import Candidate, CompanySettings, FormVersion, Posting, Publication, Submission

public = APIRouter(route_class=PublicRoute, prefix="/public/careers", tags=["careers"])


class Touch(BaseModel):
    source: str = Field("", max_length=100)
    campaign: str = Field("", max_length=120)
    referrer: str = Field("", max_length=512)


def channel(db, job, key):
    if not key:
        return "Careers"
    tracking = db.scalar(select(Posting).where(Posting.opening_id == job.id, Posting.tracking_key == key))
    if not tracking:
        return "Unverified link"
    return tracking.channel + " (shared link)" if tracking.channel != "CAREERS" else "Careers"


def attribution(db, job, touch):
    # Retain the referring hostname only. Never copy query strings or credentials.
    try:
        url = urlsplit(touch.referrer)
        host = url.hostname if url.scheme in ("https", "http") else None
    except ValueError:
        host = None
    return dict(source=channel(db, job, touch.source),
                campaign=touch.campaign.strip() if re.fullmatch(r"[\w .-]{1,120}", touch.campaign) else "",
                referrer=host if host and re.fullmatch(r"[a-z0-9.-]{1,253}", host) else "")


class Apply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int
    notice: int
    consent: bool
    key: str = Field(min_length=16, max_length=100)
    person: Person
    source: str = Field("", max_length=100)
    first_touch: Touch | None = None
    last_touch: Touch | None = None
    answers: dict[str, str | bool | float] = {}


def site(db, slug, lock=False):
    tenant = found(db.scalar(select(RecruitmentTenant).where(
        RecruitmentTenant.enabled.is_(True), RecruitmentTenant.slug == slug)))
    if lock:
        tenant = lock_company(db, tenant.id)
    config = found(db.get(CompanySettings, tenant.id))
    require(config.active, "Careers site unavailable.", 404)
    return tenant, config


def query(tenant):
    return (select(Opening, OpeningVersion, Publication, FormVersion)
        .join(Publication, Publication.opening_id == Opening.id)
        .join(OpeningVersion, (OpeningVersion.opening_id == Opening.id)
              & (OpeningVersion.version == Publication.approved_version))
        .join(FormVersion, (FormVersion.opening_id == Opening.id) & (FormVersion.version == Publication.approved_version))
        .where(Opening.tenant_id == tenant.id, Opening.status == "OPEN",
               Opening.target_count > Opening.filled_count, OpeningVersion.visibility == "PUBLIC",
               OpeningVersion.deadline >= now().date(), FormVersion.decision == "APPROVE")
        .order_by(Publication.published_at.desc()))


def active_sites(db):
    return db.scalars(select(RecruitmentTenant.slug).join(CompanySettings).where(
        RecruitmentTenant.enabled.is_(True), CompanySettings.active.is_(True)).order_by(RecruitmentTenant.slug)).all()


def default_site(db, host):
    """The careers site for a host: one bound to it, else (customer hosts in
    multi mode) the customer's only active site."""
    bound = db.scalar(select(RecruitmentTenant.slug).join(CompanySettings).where(
        RecruitmentTenant.enabled.is_(True), CompanySettings.active.is_(True),
        CompanySettings.domain == host, CompanySettings.verified_until > now()))
    if bound or not tenancy.is_multi_tenant():
        return bound
    sites = active_sites(db)
    return sites[0] if len(sites) == 1 else None


@public.get("/domain")
def domain(request: Request, db: Db):
    return {"slug": found(default_site(db, request.url.hostname))}


@public.get("/brand")
def brand(request: Request, db: Db):
    """Name, logo and colour for the candidate portal's header."""
    from app.services.payroll_settings import payslip_settings
    slug = default_site(db, request.url.hostname)
    color = None
    if slug:
        company = db.scalar(select(RecruitmentTenant).where(RecruitmentTenant.slug == slug))
        color = company_config(db, company.id).color
    name = (tenancy.current_tenant().name if tenancy.is_multi_tenant() else "") or payslip_settings(db).company_name
    return {"company": name, "slug": slug, "color": color, "logo_url": "/public/careers/logo"}


@public.get("/logo")
def logo(db: Db):
    from app.services.payroll_settings import payslip_settings
    from app.services.payslip.render import logo_bytes
    data, mime = logo_bytes(payslip_settings(db))
    return Response(content=data, media_type=mime, headers={"Cache-Control": "public, max-age=3600"})


def check_domain(slug: str, request: Request, db: Db):
    # A registered custom host is bound to just one site, including during
    # verification or after verification expires. Shared API hosts use the slug.
    require(request.url.hostname, "Site unavailable.", 404)
    binding = db.scalar(select(CompanySettings).where(CompanySettings.domain == request.url.hostname))
    if binding:
        require(binding.verified_until and utc(binding.verified_until) > now()
                and db.get(RecruitmentTenant, binding.tenant_id).slug == slug, "Site unavailable.", 404)


@public.get("/{slug}/jobs", dependencies=[Depends(check_domain)])
@public.get("/{slug}/jobs/{job_slug}", dependencies=[Depends(check_domain)])
def jobs(slug: str, db: Db, job_slug: str | None = None):
    tenant, config = site(db, slug)
    branding = company_config(db, tenant.id).model_dump(mode="json", include={
        "introduction", "logo", "banner", "contact", "privacy", "color", "benefits", "resume_mb", "optional_fields"})
    rows = query(tenant)
    if job_slug:
        rows = rows.where(Opening.slug == job_slug)
    fields = ("title description city country workplace_type employment_type skills qualifications "
              "benefits deadline version experience_min experience_max").split()
    items = [dict(slug=job.slug, posted=pub.published_at, questions=form.questions if job_slug else [],
                  **{k: getattr(version, k) for k in fields}) for job, version, pub, form in db.execute(rows)]
    require(not job_slug or items, "This vacancy is no longer accepting applications.", 404)
    return dict(company=tenant.name, notice=config.version, **branding, items=items,
                captcha_site_key=captcha.site_key())


@public.post("/{slug}/jobs/{job_slug}/apply", dependencies=[Depends(check_domain)])
def apply(slug: str, job_slug: str, request: Request, db: Db, resume: UploadFile,
          payload: str = Form(max_length=32000)):
    limit(db, "apply:" + request.client.host, 30, 60)
    captcha.verify(request, "apply")
    try:
        data = Apply.model_validate_json(payload)
    except ValidationError:
        require(False, "Check your name, email, phone and answers.", 422)
    tenant, config = site(db, slug, True)
    key = "web:" + digest(job_slug + ":" + data.key)
    reference = key[4:16].upper()
    if db.scalar(select(Submission.id).where(Submission.tenant_id == tenant.id, Submission.operation_key == key)):
        return {"ok": True, "reference": reference}
    job, version, pub, form = found(db.execute(query(tenant).where(Opening.slug == job_slug)
                                             .with_for_update()).first())
    require(data.consent and data.person.email and data.person.mobile, "Provide your contact details and consent.", 422)
    require(config.version == data.notice and version.version == data.version, "Reload the revised vacancy first.")
    allowed = {"name", "email", "mobile", *company_config(db, tenant.id).optional_fields}
    require(set(data.person.model_dump(exclude_unset=True)) <= allowed, "Unexpected application field.", 422)
    questions = {item["label"]: item for item in form.questions}
    require(data.answers.keys() <= questions.keys(), "Unknown answer.", 422)
    for label, question in questions.items():
        answer = data.answers.get(label)
        if answer is None or (isinstance(answer, str) and not answer.strip()):
            require(not question["required"], "Answer all required questions.", 422)
            continue
        require({"text": isinstance(answer, str) and len(answer) <= 1500,
                 "boolean": isinstance(answer, bool),
                 "number": type(answer) in (int, float) and math.isfinite(answer)}[question["type"]],
                "Invalid answer format.", 422)
    last = data.last_touch or Touch(source=data.source, referrer=request.headers.get("referer", "")[:512])
    first_touch = attribution(db, job, data.first_touch or last)
    last_touch = attribution(db, job, last)
    source = last_touch["source"]
    entry = Entry(**data.person.model_dump(), opening_id=job.id, source=source)
    event = ingest(db, tenant, None, entry, key, "CAREERS", company_config(db, tenant.id),
                   notice=config.version, extra=dict(answers=data.answers, notice=config.config["privacy"],
                       first_touch=first_touch, last_touch=last_touch))
    upload(db, resume, tenant.id, "Resume", submission_id=event.id)
    candidate = db.get(Candidate, event.candidate_id) if event.status == "LINKED" else None
    # At most three confirmations an hour to one address, however many forms are sent.
    if candidate and within_limit(db, "apply-mail:" + (candidate.email_key or str(candidate.id)), 3, 3600):
        send(db, tenant.id, candidate, "Application received",
             f"Thank you for applying for {version.title} at {tenant.name}. Reference {reference}.")
    else:
        from .common import queue_dispatch
        # Reference only. A contact match must not disclose another person's record.
        queue_dispatch(db, tenant.id, None, now() + timedelta(days=2), dict(
            receipt_id=event.id, subject="Application received",
            body=f"Thank you for applying. Your application reference is {reference}."))
    finish(db)
    return {"ok": True, "reference": reference}
