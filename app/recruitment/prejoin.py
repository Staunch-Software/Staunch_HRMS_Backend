"""Offer-scoped self service and item-level verification."""
import hmac
import json
import re
import secrets
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Form, Header, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.core import tenancy
from app.core.config import settings
from .public_routes import PublicRoute
from .api import Access, Db
from .common import (alert, company_config, digest, finish, found, keyed, lock_company, log,
                     now, require, send, utc)
from . import captcha
from .files import file_read, limit, readable, upload
from .records import Application, Candidate, Document, Offer, Prejoin

router = APIRouter()
public = APIRouter(route_class=PublicRoute, prefix="/public/prejoin", tags=["pre-joining"])
INVALID = "Link or session unavailable. Please request a new link from HR."
EDITABLE = ("INVITED", "DRAFT", "RETURNED")
CLOSED = ("JOINED", "CANCELLED", "NO_SHOW")
SECTIONS = {
    "Personal": "first_name middle_name last_name date_of_birth gender marital_status blood_group mobile_number",
    "Address": "address_line1 address_line2 city state postal_code country permanent_address",
    "Family": "father_spouse_name relation emergency_contact_name emergency_contact_number",
    "Identity": "pan_number aadhaar_number uan_number esi_number",
    "Bank": "bank_name account_holder_name account_number ifsc_code branch_name account_type",
    "Education": "highest_qualification university year_of_passing certifications",
    "Previous employment": "employer start_date end_date previous_employer_income previous_employer_tds",
}
FIELDS = {k: v.split() for k, v in SECTIONS.items()}
REQUIRED = "first_name date_of_birth mobile_number address_line1 city state country postal_code bank_name account_holder_name account_number ifsc_code".split()
LIMITS = dict(blood_group=10, gender=20, marital_status=30, relation=50, uan_number=30, esi_number=30,
              account_type=20, year_of_passing=20, postal_code=20, mobile_number=30, emergency_contact_number=50)
PATTERNS = dict(ifsc_code=r"[A-Z]{4}0[A-Z0-9]{6}", pan_number=r"[A-Z]{5}[0-9]{4}[A-Z]",
                aadhaar_number="[0-9]{12}", account_number="[0-9]{5,34}",
                previous_employer_income=r"[0-9]{1,10}(\.[0-9]{1,2})?",
                previous_employer_tds=r"[0-9]{1,10}(\.[0-9]{1,2})?")


def revoke(row):
    row.token_hash = row.session_hash = row.otp_hash = None
    row.session_expires = row.otp_expires = row.expires_at = None


def issue(db, tenant, person, row):
    require(person.email, "A verified email address is required.")
    revoke(row)
    token = secrets.token_urlsafe(32)
    row.token_hash = digest(token)
    row.expires_at = now() + timedelta(days=company_config(db, tenant.id).link_days)
    send(db, tenant.id, person, "Complete your pre-joining details",
         f"Open your personal link to continue.\n{tenancy.candidate_base_url().rstrip('/')}/prejoin#{token}",
         deadline=row.expires_at, guard=[row.id, row.token_hash, None])


def invite(db, tenant, person, offer):
    config = company_config(db, tenant.id)
    row = Prejoin(offer_id=offer.id, checklist=config.documents + config.optional_documents,
                  optional_documents=config.optional_documents, planned_date=offer.joining_date,
                  notice=config.privacy or "I confirm these details are accurate and may be used for joining.",
                  email_key=person.email_key)
    db.add(row)
    db.flush()
    issue(db, tenant, person, row)
    log(db, tenant.id, None, "prejoin", row.id, "INVITED")


def scoped(tenant_id):
    return (select(Prejoin, Offer, Application, Candidate)
            .join(Offer, Prejoin.offer_id == Offer.id).join(Application, Offer.application_id == Application.id)
            .join(Candidate, Application.candidate_id == Candidate.id)
            .where(Application.tenant_id == tenant_id, Candidate.tenant_id == tenant_id))


def internal(db, access, record_id, version=None):
    access.require_hr()
    tenant = lock_company(db, access.tenant.id)
    row, offer, app, person = found(db.execute(scoped(tenant.id).where(
        Prejoin.id == record_id).with_for_update().execution_options(populate_existing=True)).first())
    if version is not None:
        require(row.version == version, "The record changed. Refresh and try again.")
    return tenant, row, offer, app, person


def external(db, secret, otp=False):
    match = (Prejoin.token_hash if otp else Prejoin.session_hash) == digest(secret)
    tenant_id = db.scalar(select(Application.tenant_id).join(Offer, Application.id == Offer.application_id)
                          .join(Prejoin, Offer.id == Prejoin.offer_id).where(match))
    require(tenant_id, INVALID, 401)
    tenant = lock_company(db, tenant_id)
    result = db.execute(scoped(tenant_id).where(match).with_for_update().execution_options(populate_existing=True)).first()
    require(result, INVALID, 401)
    row, offer, app, person = result
    require(row.status not in CLOSED and app.active and offer.status == "ACCEPTED"
            and row.email_key == person.email_key and row.expires_at and utc(row.expires_at) > now()
            and (otp or (row.session_expires and utc(row.session_expires) > now())), INVALID, 401)
    return tenant, row, offer, app, person


class Token(BaseModel):
    token: str = Field(max_length=128)


class Code(Token):
    code: str = Field(pattern="^[0-9]{6}$")


@public.get("/captcha")
def captcha_config():
    return {"site_key": captcha.site_key()}


@public.post("/otp")
def otp(data: Token, request: Request, db: Db):
    limit(db, "otp-ip:" + request.client.host, 30, 60)
    limit(db, "otp-m:" + data.token, 1, 60)
    limit(db, "otp-h:" + data.token, 5, 3600)
    captcha.verify(request, "otp")
    tenant, row, _, _, person = external(db, data.token, True)
    code = f"{secrets.randbelow(1000000):06d}"
    row.otp_hash = keyed(row.token_hash + code)
    row.otp_expires = now() + timedelta(minutes=10)
    row.attempts = 0
    send(db, tenant.id, person, "Pre-joining verification", f"Your code is {code}. It expires in ten minutes.",
         deadline=row.otp_expires, guard=[row.id, row.token_hash, row.otp_hash])
    return finish(db)


@public.post("/verify")
def verify(data: Code, request: Request, db: Db):
    limit(db, "verify:" + request.client.host, 30, 60)
    tenant, row, _, _, _ = external(db, data.token, True)
    error = "Incorrect or expired verification code."
    require(row.otp_hash and row.attempts < 5 and utc(row.otp_expires) > now(), error, 401)
    if not hmac.compare_digest(row.otp_hash, keyed(row.token_hash + data.code)):
        row.attempts += 1
        finish(db)
        require(False, error, 401)
    row.otp_hash = None
    session = secrets.token_urlsafe(32)
    row.session_hash, row.session_expires = digest(session), now() + timedelta(hours=2)
    log(db, tenant.id, None, "prejoin", row.id, "OTP_VERIFIED")
    finish(db)
    return {"session": session}


def current_files(db, row):
    return {doc.field: doc for doc in db.scalars(select(Document).where(
        Document.prejoin_id == row.id).order_by(Document.id))}


def review_documents(row, docs):
    # Use the original invitation's checklist even after a company changes its settings.
    return [k for k in row.checklist if k in docs or k not in (row.optional_documents or [])]


def summary(row, offer, app, person):
    return dict(id=row.id, version=row.version, name=person.name, status=row.status, planned_date=row.planned_date,
                title=json.loads(offer.snapshot)["title"], employee_id=row.employee_id, application_id=app.id)


def details(db, tenant, row, offer, app, person):
    return dict(**summary(row, offer, app, person), company=tenant.name, document_mb=company_config(db, tenant.id).document_mb, fields=FIELDS, required=REQUIRED,
                email=person.email, draft=json.loads(row.draft), reviews=json.loads(row.reviews),
                notice=row.notice, checklist=row.checklist, optional_documents=row.optional_documents or [],
                files=[file_read(d) for d in current_files(db, row).values()])


@router.get("/prejoin")
def records(db: Db, access: Access):
    access.require_hr()
    return [summary(*item) for item in db.execute(scoped(access.tenant.id).order_by(Prejoin.id.desc()))]


@router.get("/prejoin/{record_id}")
def read(record_id: int, db: Db, access: Access):
    context = internal(db, access, record_id)
    result = details(db, *context)
    log(db, access.tenant.id, access.user, "prejoin", record_id, "VIEW")
    finish(db)
    return result


@public.get("/me")
def me(db: Db, x_prejoin_session: str = Header()):
    return details(db, *external(db, x_prejoin_session))


@public.post("/logout")
def logout(db: Db, x_prejoin_session: str = Header()):
    _, row, *_ = external(db, x_prejoin_session)
    row.session_hash = row.session_expires = None
    return finish(db)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int
    values: dict[str, str]
    submit: bool = False
    consent: bool = False
    evidence: str = Field("", max_length=500)


def validate(values, final):
    require(set(values) <= set(sum(FIELDS.values(), [])), "Unexpected field.", 422)
    india = values.get("country", "India").lower() in ("india", "in", "")
    patterns = {**PATTERNS, "mobile_number": r"[6-9][0-9]{9}" if india else r"\+[1-9][0-9]{7,14}"}
    if india:
        patterns["postal_code"] = "[0-9]{6}"
    for key, value in values.items():
        require(len(value) <= LIMITS.get(key, 100) and re.fullmatch(patterns.get(key, r".+"), value),
                "Invalid " + key.replace("_", " "), 422)
        if key in ("date_of_birth", "start_date", "end_date"):
            try:
                require(date.fromisoformat(value) < now().date(), "Enter a past date.", 422)
            except ValueError:
                require(False, "Invalid date.", 422)
    if values.get("start_date") and values.get("end_date"):
        require(values["start_date"] <= values["end_date"], "Check previous employment dates.", 422)
    if final:
        missing = [k.replace("_", " ") for k in REQUIRED if not values.get(k)]
        require(not missing, "Complete " + ", ".join(missing), 422)


def changed_item(row, reviews, item):
    review = reviews.get(item, {})
    if row.status == "RETURNED":
        require(review.get("status") in ("RETURNED", "CORRECTED"),
                "Only items returned by HR may change.")
        # Preserve correction scope until the candidate submits the whole correction.
        reviews[item] = dict(review, status="CORRECTED")
    else:
        require(not row.consent_at and not review, "This item is locked for review.")


def save(db, context, data, actor=None):
    tenant, row, offer, app, person = context
    require(row.version == data.version and row.status in EDITABLE, "Refresh or wait for HR review.")
    require(not actor or data.evidence.strip(), "Record consent evidence for assisted entry.", 422)
    values = {k: v.strip() for k, v in data.values.items() if v.strip()}
    validate(values, data.submit)
    reviews, prior = json.loads(row.reviews), json.loads(row.draft)
    for section, fields in FIELDS.items():
        if any(values.get(k) != prior.get(k) for k in fields):
            changed_item(row, reviews, section)
    row.draft = json.dumps(values)
    row.reviews = json.dumps(reviews)
    if row.status != "RETURNED":
        row.status = "DRAFT"
    row.version += 1
    if data.submit:
        require(data.consent, "Confirm the declaration first.", 422)
        docs = current_files(db, row)
        require(all(k in docs and readable(docs[k].status) for k in review_documents(row, docs)),
                "All required documents must clear scanning.")
        require(all(item["status"] != "RETURNED" for item in reviews.values()), "Correct each returned item.")
        row.reviews = json.dumps({k: v for k, v in reviews.items() if v["status"] != "CORRECTED"})
        row.status = "SUBMITTED"
        row.consent_at = now()
        log(db, tenant.id, actor, "prejoin", row.id, "CONSENT", digest(row.notice))
        alert(db, tenant.id, "Pre-joining documents ready for review")
    log(db, tenant.id, actor, "prejoin", row.id, row.status, data.evidence if actor else None)
    return finish(db)


@router.put("/prejoin/{record_id}")
def assisted(record_id: int, data: Draft, db: Db, access: Access):
    return save(db, internal(db, access, record_id), data, access.user)


@public.put("/me")
def save_own(data: Draft, db: Db, x_prejoin_session: str = Header()):
    return save(db, external(db, x_prejoin_session), data)


def attach(db, context, field, file, version, actor=None, evidence=None):
    tenant, row, _, _, _ = context
    require(not actor or (evidence and evidence.strip()), "Record consent evidence.", 422)
    require(row.version == version and row.status in EDITABLE and field in row.checklist, "Upload unavailable.")
    reviews = json.loads(row.reviews)
    changed_item(row, reviews, field)
    doc = upload(db, file, tenant.id, field, prejoin_id=row.id)
    row.reviews = json.dumps(reviews)
    row.version += 1
    log(db, tenant.id, actor, "file", doc.id, "UPLOADED", evidence)
    finish(db)
    return file_read(doc)


@public.post("/me/files")
def own_file(field: str, version: int, file: UploadFile, db: Db, x_prejoin_session: str = Header()):
    return attach(db, external(db, x_prejoin_session), field, file, version)


@router.post("/prejoin/{record_id}/files")
def staff_file(record_id: int, field: str, version: int, file: UploadFile, db: Db, access: Access,
               evidence: str = Form(max_length=500)):
    return attach(db, internal(db, access, record_id), field, file, version, access.user, evidence)


class Review(BaseModel):
    version: int
    action: Literal["VERIFIED", "RETURNED", "RESEND", "REVOKE", "DEFER", "NO_SHOW", "CANCELLED"]
    item: str = ""
    reason: str = Field("", max_length=1000)
    planned_date: date | None = None


@router.post("/prejoin/{record_id}/review")
def review(record_id: int, data: Review, db: Db, access: Access):
    tenant, row, offer, app, person = internal(db, access, record_id, data.version)
    action = data.action
    require(row.status not in CLOSED and app.active and offer.status == "ACCEPTED", "Pre-joining is closed.")
    require(action in ("VERIFIED", "RESEND") or data.reason.strip(), "Enter a reason.", 422)
    if action == "RESEND":
        require(person.email_key == row.email_key, "The candidate's verified address changed.")
        issue(db, tenant, person, row)
    elif action == "REVOKE":
        revoke(row)
    elif action == "DEFER":
        require(data.planned_date and data.planned_date > row.planned_date, "Choose a later date.", 422)
        row.planned_date = data.planned_date
    elif action in ("CANCELLED", "NO_SHOW"):
        require(action != "NO_SHOW" or now().date() >= row.planned_date, "Joining date has not arrived.")
        revoke(row)
        row.status = app.stage = action
        app.active = False
        offer.status = action
        log(db, tenant.id, access.user, "application", app.id, action, data.reason)
    else:
        docs = current_files(db, row)
        items = [*FIELDS, *review_documents(row, docs)]
        reviews = json.loads(row.reviews)
        state = reviews.get(data.item, {}).get("status")
        reopening = action == "RETURNED" and state == "VERIFIED"
        require(data.item in items and (
            (row.status in ("SUBMITTED", "RETURNED") and not state)
            or (reopening and row.status in ("SUBMITTED", "RETURNED", "VERIFIED"))),
            "This item is locked.")
        if data.item in row.checklist:
            require(data.item in docs and readable(docs[data.item].status), "File is unavailable.")
        reviews[data.item] = dict(status=action, reason=data.reason, reviewer=access.user.id, at=now().isoformat())
        row.reviews = json.dumps(reviews)
        if action == "RETURNED":
            row.status = "RETURNED"
            send(db, tenant.id, person, "Pre-joining correction requested",
                 "Use your personal link to review the requested changes.")
        elif all(reviews.get(k, {}).get("status") == "VERIFIED" for k in items):
            row.status = "VERIFIED"
            alert(db, tenant.id, "Joining verification complete")
    log(db, tenant.id, access.user, "prejoin", row.id, action, data.item + " " + data.reason)
    return finish(db)
