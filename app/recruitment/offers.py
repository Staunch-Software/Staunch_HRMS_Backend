import io
import json
from datetime import date
from decimal import Decimal
from html import escape
from typing import Literal

from fastapi import APIRouter, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from xhtml2pdf import pisa

from app.core.crypto import decrypt_bytes, encrypt_bytes
from app.models.org import WorkLocation
from app.models.pay_group import PayGroup
from app.services.approval_settings import REQUEST_OFFER, company_approval_steps
from app.services.payroll_engine.formula.tester import TestInputError, run_test
from .settings import authorize
from .service import validate_approvers
from .api import Access, Db
from .common import (alert, application, company_config, finish, found, lock_company,
                     log, now, owned, require, send)
from .models import HiringRequestVersion, Opening
from .pipeline import timeline
from .records import Application, Candidate, Offer
from .schemas import Money, OptionalText

router = APIRouter()


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    monthly_salary: Money | None = None
    daily_wage: Money | None = None
    fixed_monthly_amount: Money | None = None
    pf_cap: Money | None = None
    skill_level: str | None = Field(None, max_length=50)
    pf_applicable: bool | None = None
    esi_applicable: bool | None = None
    extra: dict[str, str | float | bool] = {}


class Proposal(BaseModel):
    version: int
    pay_group_id: int
    location_id: int
    annual_ctc: Money
    profile: Profile
    joining_date: date
    expires_on: date
    terms: OptionalText = ""


class Decision(BaseModel):
    version: int
    action: Literal["SUBMIT", "APPROVE", "REJECT", "SEND", "ACCEPT", "DECLINE", "NEGOTIATE", "CANCEL"]
    reason: OptionalText = ""
    verified_email: str | None = None


def calculate(db, tenant_id, group_id, day, profile):
    config = company_config(db, tenant_id)
    require(group_id in config.pay_groups, "Assign this pay group to the company first.", 422)
    group = found(db.get(PayGroup, group_id))
    require(group.is_active and group.definition, "Choose an active formula pay group.")
    try:
        output = run_test(db, group.definition, None, None, profile, None, day.strftime("%Y-%m"), False)
    except (TestInputError, ValueError, ArithmeticError):
        require(False, "Check the profile and formula inputs.", 422)
    require(output["ok"], (output["error"] or {}).get("message", "Check the pay group definition."), 422)
    totals = output["totals"]
    annual = (Decimal(str(totals["gross"])) + Decimal(str(totals["employer_cost"]))) * 12
    return jsonable_encoder(dict(group=group.name, definition_version=group.definition_version,
        totals=totals, annual_cost=str(annual.quantize(Decimal("0.01"))),
        lines=[dict(name=line["component_name"], amount=line["resolved_amount"], type=line["component_type"])
               for line in output["line_items"] if line.get("component_type") in ("Earning", "Deduction", "EmployerCost")]))


def proposal(db, access, app, data):
    job = owned(db, Opening, app.tenant_id, app.opening_id)
    from .common import published
    require(job.status == "OPEN" and job.filled_count < job.target_count, "No open position remains.")
    job_version = published(db, job)
    require(app.active and app.stage in ("SELECTED", "OFFER"), "Select the candidate first.")
    require(data.joining_date >= data.expires_on >= now().date(), "Check offer and joining dates.", 422)
    require(job_version.currency == "INR", "The current payroll engine supports INR offers.")
    config = company_config(db, app.tenant_id)
    require(data.location_id in config.locations, "Select an assigned work location.", 422)
    location = found(db.get(WorkLocation, data.location_id))
    require(location.status == "Active", "Work location is inactive.")
    snapshot = db.get(HiringRequestVersion, (job.request_id, job.request_revision))
    candidate = owned(db, Candidate, app.tenant_id, app.candidate_id)
    profile = data.profile.model_dump(mode="json", exclude_none=True)
    breakup = calculate(db, app.tenant_id, data.pay_group_id, data.joining_date, profile)
    from .records import CompanySettings
    return dict(currency=job_version.currency, template_version=db.get(CompanySettings, app.tenant_id).version,
                company=access.tenant.name, candidate=candidate.name, title=job_version.title,
                brand=config.color, opening_version=job_version.version, location=location.name, location_id=location.id,
                department_id=snapshot.department_id, designation_id=snapshot.designation_id,
                manager_id=snapshot.hiring_manager_id, employment_type=job_version.employment_type,
                profile=profile, breakup=breakup, terms=data.terms or config.terms,
                within_budget=job_version.salary_min <= data.annual_ctc <= job_version.salary_max)


@router.post("/applications/{app_id}/offer-preview")
def preview(app_id: int, data: Proposal, db: Db, access: Access):
    authorize(db, access, "offer")
    return proposal(db, access, application(db, access, app_id, data.version), data)


def latest(db, app_id):
    return db.scalar(select(Offer).where(Offer.application_id == app_id).order_by(Offer.revision.desc()).limit(1))


@router.post("/applications/{app_id}/offers")
def draft(app_id: int, data: Proposal, db: Db, access: Access):
    authorize(db, access, "offer")
    tenant = lock_company(db, access.tenant.id)
    app = application(db, access, app_id, data.version)
    prior = latest(db, app_id)
    require(not prior or prior.status in ("NEGOTIATING", "REJECTED", "EXPIRED", "CANCELLED"),
            "Close the previous revision or record negotiation first.")
    values = proposal(db, access, app, data)
    require(values["within_budget"], "The proposed CTC is outside the approved range.")
    require(data.annual_ctc > 0 and Decimal(values["breakup"]["annual_cost"]) == data.annual_ctc,
            "Reconcile annual CTC with the calculated annual employer cost.")
    config = company_config(db, tenant.id)
    steps = company_approval_steps(REQUEST_OFFER, hr_id=tenant.hr_approver_id,
                                   offer_approvers=config.offer_approvers)
    route = [uid for _, uid in steps]
    validate_approvers(db, tenant, [("offer", uid, "HR") for uid in route],
                       {access.user.id, values["manager_id"]})
    row = Offer(application_id=app.id, maker_id=access.user.id, approver_id=route[0], approval_route=route,
                revision=prior.revision + 1 if prior else 1, status="DRAFT", pay_group_id=data.pay_group_id,
                snapshot=json.dumps(values), annual_ctc=data.annual_ctc, joining_date=data.joining_date,
                expires_on=data.expires_on)
    db.add(row)
    app.stage = "OFFER"
    app.version += 1
    db.flush()
    log(db, tenant.id, access.user, "offer", row.id, "DRAFT")
    return finish(db)


def pdf(row):
    v = json.loads(row.snapshot)
    lines = "".join(f"<tr><td>{escape(item['name'])}</td><td>{item['type']}</td>"
                    f"<td>{item['amount']:,.2f}</td></tr>" for item in v["breakup"]["lines"])
    html = f"""<html><head><style>@page {{size: A4; margin: 2cm}}
    body {{font-family: Helvetica; color: #17334a; font-size: 11pt; line-height: 1.5}}
    h1 {{color: {v.get('brand', '#155e75')}; font-size: 21pt}} td {{padding: 4pt; border-bottom: 1px solid #cedde1}}
    </style></head><body><h1>{escape(v['company'])}</h1><h2>Offer of employment</h2>
    <p>Dear {escape(v['candidate'])},</p>
    <p>We are pleased to offer you the position of {escape(v['title'])} at {escape(v['location'])}.
    Your proposed joining date is {row.joining_date:%d %B %Y}.</p>
    <p>Annual cost to company is INR {row.annual_ctc:,.2f}.</p>
    <h3>Monthly salary components in INR</h3><table>{lines}</table>
    <p>{escape(v['terms']).replace(chr(10), '<br/>')}</p>
    <p>Please respond by {row.expires_on:%d %B %Y}.</p>
    <p>Human Resources<br/>{escape(v['company'])}</p><p>Offer {row.id} / revision {row.revision}</p>
    </body></html>"""
    output = io.BytesIO()
    require(not pisa.CreatePDF(html, dest=output).err, "Could not render the offer.", 500)
    return encrypt_bytes(output.getvalue())


def offers_for(tenant_id):
    return select(Offer).join(Application).where(Application.tenant_id == tenant_id)


@router.get("/offers")
def offers(db: Db, access: Access):
    authorize(db, access, "offer")
    return [dict(id=row.id, version=row.version, revision=row.revision, status=row.status,
                 application_id=row.application_id, annual_ctc=row.annual_ctc, expires_on=row.expires_on,
                 joining_date=row.joining_date, snapshot=json.loads(row.snapshot), has_pdf=bool(row.letter),
                 approval_route=row.approval_route or [row.approver_id], current_approver=row.approver_id,
                 can_approve=row.approver_id == access.user.id, history=timeline(db, access.tenant.id, "offer", row.id))
            for row in db.scalars(offers_for(access.tenant.id).order_by(Offer.id.desc()))]


@router.get("/offers/{offer_id}/letter")
def letter(offer_id: int, db: Db, access: Access):
    authorize(db, access, "offer")
    row = found(db.scalar(offers_for(access.tenant.id).where(Offer.id == offer_id)))
    require(row.letter, "Approve the offer before downloading.")
    content = decrypt_bytes(row.letter)
    log(db, access.tenant.id, access.user, "offer", row.id, "PDF_DOWNLOAD")
    finish(db)
    return Response(content, media_type="application/pdf", headers={"Cache-Control": "no-store",
                    "Content-Disposition": 'attachment; filename="Offer.pdf"'})


@router.post("/offers/{offer_id}")
def decide(offer_id: int, data: Decision, db: Db, access: Access):
    authorize(db, access, "offer")
    tenant = lock_company(db, access.tenant.id)
    row = found(db.scalar(offers_for(tenant.id).where(Offer.id == offer_id).with_for_update()))
    app = application(db, access, row.application_id)
    require(row.version == data.version and row == latest(db, app.id) and app.active,
            "The offer changed or is no longer current.")
    allowed = {"DRAFT": ["SUBMIT", "CANCEL"], "PENDING": ["APPROVE", "REJECT"],
               "APPROVED": ["SEND", "CANCEL"], "SENT": ["ACCEPT", "DECLINE", "NEGOTIATE", "CANCEL"]}
    action = data.action
    require(action in allowed.get(row.status, []), "This action is unavailable.")
    if action in ("REJECT", "DECLINE", "NEGOTIATE", "ACCEPT", "CANCEL"):
        require(data.reason, "Record the reason or candidate response evidence.", 422)
    if action not in ("REJECT", "CANCEL", "DECLINE"):
        require(row.expires_on >= now().date(), "This offer expired.")
        job = owned(db, Opening, tenant.id, app.opening_id)
        require(job.status == "OPEN" and job.filled_count < job.target_count, "No open position remains.")
    if action in ("APPROVE", "REJECT"):
        require(access.user.id == row.approver_id and access.user.id != row.maker_id, "Assigned approver required.", 403)
    person = owned(db, Candidate, tenant.id, app.candidate_id)
    if action == "SUBMIT":
        alert(db, tenant.id, "Offer approval required", [row.approver_id])
    if action == "APPROVE":
        route = row.approval_route or [row.approver_id]
        index = route.index(row.approver_id)
        if index + 1 < len(route):
            row.approver_id = route[index + 1]
            validate_approvers(db, tenant, [("offer", row.approver_id, "HR")], {row.maker_id})
            log(db, tenant.id, access.user, "offer", row.id, "STEP_APPROVED", data.reason)
            alert(db, tenant.id, "Offer approval required", [row.approver_id])
            return finish(db)
        row.letter = pdf(row)
        for previous in db.scalars(select(Offer).where(Offer.application_id == app.id,
                Offer.revision < row.revision, Offer.status == "NEGOTIATING").with_for_update()):
            previous.status = "SUPERSEDED"
            log(db, tenant.id, access.user, "offer", previous.id, "SUPERSEDED",
                f"Replaced by approved revision {row.revision}")
        alert(db, tenant.id, "Offer approved", [row.maker_id])
    if action == "SEND":
        require(person.email and person.email == (data.verified_email or "").lower(),
                "Confirm the verified candidate email address.", 422)
        row.sent_at = now()
        send(db, tenant.id, person, "Your offer of employment",
             "Please review the attached offer and reply to HR before the stated deadline.", offer_id=row.id)
    if action in ("ACCEPT", "DECLINE"):
        row.responded_at = now()
        if action == "ACCEPT":
            from .prejoin import invite
            app.stage = "PREJOIN"
            invite(db, tenant, person, row)
        else:
            app.stage, app.active = "DECLINED", False
        log(db, tenant.id, access.user, "application", app.id, app.stage)
    row.status = {"SUBMIT": "PENDING", "SEND": "SENT", "APPROVE": "APPROVED", "REJECT": "REJECTED",
                  "ACCEPT": "ACCEPTED", "DECLINE": "DECLINED", "NEGOTIATE": "NEGOTIATING", "CANCEL": "CANCELLED"}[action]
    log(db, tenant.id, access.user, "offer", row.id, row.status, data.reason)
    return finish(db)
