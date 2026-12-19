from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator
from sqlalchemy import select

from app.models.org import Department, Designation, WorkLocation
from .models import RecruitmentDepartment
from app.models.pay_group import PayGroup

from .api import Access, Db
from .common import admin, company_config, finish, lock_company, log, pending_offer_approvers, require, staff
from .records import CompanySettings
from .schemas import Label, OptionalText, RequiredText

router = APIRouter()


class RoundTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    department_id: int
    designation_id: int | None = None
    number: int = Field(ge=1, le=30)
    title: Label
    mode: Literal["OFFICE", "PHONE", "VIRTUAL"]
    criteria: list[Label] = Field(min_length=1, max_length=20)
    rating_max: int = Field(default=5, ge=2, le=10)


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rounds: list[RoundTemplate] = Field(default_factory=list, max_length=300)
    locale: str = Field("en-IN", pattern=r"^[a-z]{2,3}(-[A-Z]{2})?$")
    timezone: Label = "Asia/Kolkata"
    staff_email: bool = True
    staff_in_app: bool = True
    offer_approvers: list[int] = Field(default_factory=list, max_length=10)
    resume_mb: int = Field(10, ge=1, le=10)
    document_mb: int = Field(5, ge=1, le=5)
    optional_fields: list[Literal["company", "experience", "notice_days"]] = ["company", "experience"]
    rejection_reasons: list[Label] = Field(default_factory=list, max_length=50)
    sources: list[Label] = Field(default_factory=list, max_length=50)
    export_users: list[int] = []
    audit_users: list[int] = []
    offer_users: list[int] | None = None
    match_users: list[int] | None = None
    introduction: OptionalText = ""
    logo: HttpUrl | None = None
    banner: HttpUrl | None = None
    color: str = Field("#155e75", pattern="^#[0-9a-fA-F]{6}$")
    contact: OptionalText = ""
    benefits: OptionalText = ""
    privacy: OptionalText = ""
    stages: list[Label] = Field(default_factory=lambda: ["SCREENING", "SHORTLISTED"], max_length=20)
    criteria: list[Label] = Field(default_factory=lambda: ["Technical skills", "Communication"], min_length=1, max_length=20)
    documents: list[Label] = Field(default_factory=lambda: ["Identity proof", "Bank proof"], min_length=1, max_length=20)
    optional_documents: list[Label] = Field(default_factory=list, max_length=20)
    terms: RequiredText = "Employment is subject to verification of the submitted documents."
    link_days: int = Field(7, ge=1, le=30)
    retention_days: int | None = Field(None, ge=1, le=3650)
    allow_reapply: bool = False
    pay_groups: list[int] = []
    locations: list[int] = []

    @model_validator(mode="after")
    def validate_lists(self):
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Select a valid IANA time zone.") from None
        if not self.staff_email and not self.staff_in_app:
            raise ValueError("Keep at least one staff alert channel enabled.")
        if len(set(self.offer_approvers)) != len(self.offer_approvers):
            raise ValueError("Each offer approver must be distinct.")
        reserved = {"APPLIED", "INTERVIEW", "SELECTED", "HOLD", "OFFER", "ACCEPTED", "JOINED",
                    "REJECTED", "WITHDRAWN", "DECLINED", "NO_SHOW", "PREJOIN"}
        reserved.add("CANCELLED")
        numbers = set()
        for r in self.rounds:
            key = (r.department_id, r.designation_id, r.number)
            require(key not in numbers, "Round numbers must be unique within each template.", 422)
            numbers.add(key)
            require(len(set(r.criteria)) == len(r.criteria), "Use distinct interview criteria.", 422)
        for choices in (self.stages, self.criteria, self.documents + self.optional_documents, self.optional_fields,
                        self.rejection_reasons, self.sources):
            require(len(set(choices)) == len(choices), "Use unique list entries.", 422)
        require(not reserved.intersection(self.stages) and not set(self.documents + self.optional_documents).intersection({"Personal", "Address", "Family", "Identity", "Bank", "Education", "Previous employment"}),
                "Choose distinct stage and document names.", 422)
        return self


class SettingsInput(BaseModel):
    version: int
    active: bool
    config: Preferences


def structure(db, tid):
    departments = db.scalars(select(Department).join(RecruitmentDepartment).where(
        RecruitmentDepartment.tenant_id == tid, Department.status == "Active").order_by(Department.name)).all()
    ids = [d.id for d in departments]
    positions = db.scalars(select(Designation).where(Designation.status == "Active",
                           Designation.department_id.in_(ids)).order_by(Designation.name)).all()
    return ([dict(id=d.id, name=d.name) for d in departments],
            [dict(id=p.id, name=p.name, department_id=p.department_id) for p in positions])


def rights(access, config):
    return {name: access.user.id == access.tenant.hr_approver_id or ids is None or access.user.id in ids
            for name, ids in (("export", config.export_users), ("audit", config.audit_users),
                              ("offer", config.offer_users), ("match", config.match_users))}


def authorize(db, access, action):
    access.require_hr()
    require(rights(access, company_config(db, access.tenant.id))[action], "Permission required.", 403)


@router.get("/settings")
def get_settings(db: Db, access: Access):
    access.require_hr()
    tenant = access.tenant
    row = db.get(CompanySettings, tenant.id)
    config = company_config(db, tenant.id)
    is_admin = access.user.id == tenant.hr_approver_id
    groups = select(PayGroup).where(PayGroup.is_active.is_(True))
    locations = select(WorkLocation).where(WorkLocation.status == "Active")
    if not is_admin:
        groups = groups.where(PayGroup.id.in_(config.pay_groups))
        locations = locations.where(WorkLocation.id.in_(config.locations))
    departments, designations = structure(db, tenant.id)
    return dict(departments=departments, designations=designations, rights=rights(access, config),
                recruiters=[dict(id=u.id, name=u.username) for u in staff(db, tenant.id, ["HR"]) if u.role == "HR"],
                domain=row.domain if row else None, verified_until=row.verified_until if row else None,
                version=row.version if row else 0, active=bool(row and row.active), slug=tenant.slug,
                config=config, admin=is_admin, hr_approver=tenant.hr_approver_id, user_id=access.user.id,
                members=[dict(id=u.id, name=u.username) for u in staff(db, tenant.id) if u.employee_id],
                groups=[dict(id=g.id, name=g.name) for g in db.scalars(groups) if g.definition],
                locations=[dict(id=l.id, name=l.name) for l in db.scalars(locations)])


@router.put("/settings")
def save_settings(payload: SettingsInput, db: Db, access: Access):
    admin(access)
    tenant = lock_company(db, access.tenant.id)
    row = db.get(CompanySettings, tenant.id)
    require(payload.version == (row.version if row else 0), "Settings changed. Refresh to continue.")
    require(not payload.active or payload.config.privacy, "Add a privacy notice before enabling careers.", 422)
    if payload.active:
        for url in [payload.config.logo, payload.config.banner]:
            require(not url or (url.scheme == "https" and not url.username and not url.password),
                    "Use HTTPS media URLs without embedded credentials.", 422)
    departments, positions = structure(db, tenant.id)
    dept_ids = {d["id"] for d in departments}
    valid = {(p["department_id"], p["id"]) for p in positions}
    for r in payload.config.rounds:
        require(r.department_id in dept_ids and (r.designation_id is None or (r.department_id, r.designation_id) in valid),
                "Choose a designation and department assigned to this company.", 422)
    permitted = {u.id for u in staff(db, tenant.id, ["HR"]) if u.role == "HR"}
    for allowed in (payload.config.export_users, payload.config.audit_users,
                    payload.config.offer_users, payload.config.match_users):
        require(set(allowed or []) <= permitted, "Choose active HR members from this company.", 422)
    eligible = permitted if payload.config.offer_users is None else set(payload.config.offer_users)
    eligible = eligible | {tenant.hr_approver_id}
    require(pending_offer_approvers(db, tenant.id) <= eligible,
            "Complete outstanding offer reviews before removing an assigned approver.")
    require(set(payload.config.offer_approvers) <= eligible,
            "Select HR approvers with permission to review offers.", 422)
    for model, ids in ((WorkLocation, payload.config.locations), (PayGroup, payload.config.pay_groups)):
        require(set(db.scalars(select(model.id).where(model.id.in_(ids)))) == set(ids), "Unknown assignment.", 422)
    if row is None:
        row = CompanySettings(tenant_id=tenant.id)
        db.add(row)
    row.active = payload.active
    row.config = payload.config.model_dump(mode="json")
    log(db, tenant.id, access.user, "settings", tenant.id, "SETTINGS_UPDATED")
    return finish(db)
