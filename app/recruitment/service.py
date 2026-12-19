from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.services.approval_settings import REQUEST_HIRING, company_approval_steps
from app.models.employee import Employee
from app.models.org import Department, Designation
from app.recruitment.models import (
    HiringApproval, HiringRequest, HiringRequestVersion, Opening, OpeningVersion,
    RecruitmentDepartment, RecruitmentMember, RecruitmentTenant,
)
from app.models.user import AdminUser, ROLE_HR
from app.recruitment.schemas import DecisionInput, OpeningCreate, OpeningRead, OpeningValues, RequestRead, RequestValues
from app.services import audit
from app.services.reporting import employee_full_name

HR = "HR"
MANAGER = "MANAGER"
APPROVER = "APPROVER"


@dataclass(frozen=True)
class RecruitmentAccess:
    tenant: RecruitmentTenant
    user: AdminUser
    role: str

    def require_hr(self):
        if self.role != HR:
            raise HTTPException(403, "Recruiter access is required.")


def memberships(db: Session, user: AdminUser):
    query = (
        select(RecruitmentTenant, RecruitmentMember.role)
        .join(RecruitmentMember, RecruitmentMember.tenant_id == RecruitmentTenant.id)
        .where(RecruitmentTenant.enabled.is_(True), RecruitmentMember.user_id == user.id)
    )
    if user.role != ROLE_HR:
        query = query.where(RecruitmentMember.role != HR)
    return query


def department_scope(access: RecruitmentAccess):
    query = (
        select(Department)
        .join(RecruitmentDepartment, RecruitmentDepartment.department_id == Department.id)
        .where(RecruitmentDepartment.tenant_id == access.tenant.id, func.lower(Department.status) == "active")
    )
    if access.role == HR:
        return query
    employee = access.user.employee
    if access.role == MANAGER and employee and (employee.status or "").lower() == "active":
        return query.where(Department.manager_employee_id == employee.id)
    return query.where(False)


def replacement_employee(db: Session, department_id: int, employee_id: int | None):
    if employee_id is None:
        return None
    return db.scalar(select(Employee).where(Employee.id == employee_id, Employee.department_id == department_id))


def validate_request(db: Session, access: RecruitmentAccess, values: RequestValues) -> dict:
    department = db.scalar(department_scope(access).where(Department.id == values.department_id))
    if department is None:
        raise HTTPException(422, "Choose an active department you can hire for.")
    designation = db.get(Designation, values.designation_id)
    if (
        designation is None or designation.department_id != department.id
        or (designation.status or "").lower() != "active"
    ):
        raise HTTPException(422, "Choose an active designation from the selected department.")
    manager = db.scalar(
        select(AdminUser).join(Employee, Employee.id == AdminUser.employee_id)
        .join(RecruitmentMember, RecruitmentMember.user_id == AdminUser.id)
        .where(
            AdminUser.employee_id == department.manager_employee_id, AdminUser.is_active.is_(True),
            func.lower(Employee.status) == "active",
            RecruitmentMember.tenant_id == access.tenant.id, RecruitmentMember.role.in_((MANAGER, HR)),
        )
    )
    if manager is None:
        raise HTTPException(422, "The department needs an active manager with Recruitment access.")
    employee = replacement_employee(db, department.id, values.replaces_employee_id)
    if values.replaces_employee_id and employee is None:
        raise HTTPException(422, "Choose a replacement employee from the selected department.")
    return {
        "hiring_manager_id": manager.id, "department_name": department.name, "designation_name": designation.name,
        "hiring_manager_name": employee_full_name(manager.employee) or manager.username,
        "replacement_employee_name": employee_full_name(employee) if employee else None,
    }


def visible_requests(access: RecruitmentAccess):
    query = select(HiringRequest).where(HiringRequest.tenant_id == access.tenant.id)
    if access.role == HR:
        return query
    assignment = select(HiringApproval.request_id).where(
        HiringApproval.request_id == HiringRequest.id,
        HiringApproval.revision == HiringRequest.revision,
        HiringApproval.approver_id == access.user.id,
    )
    return query.where(or_(HiringRequest.requester_id == access.user.id, assignment.exists()))


def find_request(db: Session, access: RecruitmentAccess, request_id: int, expected_version: int | None = None):
    query = visible_requests(access).where(HiringRequest.id == request_id)
    if expected_version is not None:
        query = query.with_for_update()
    row = db.scalar(query)
    if row is None:
        raise HTTPException(404, "Hiring request not found.")
    if expected_version is not None and row.version != expected_version:
        raise HTTPException(409, "This hiring request changed. Refresh and try again.")
    return row


def approvals_for(db: Session, row: HiringRequest):
    return db.scalars(
        select(HiringApproval).where(HiringApproval.request_id == row.id)
        .order_by(HiringApproval.revision, HiringApproval.sequence)
    ).all()


def assigned_step(row: HiringRequest, approvals, access: RecruitmentAccess):
    if row.status != "PENDING":
        return None
    step = next((s for s in approvals if s.revision == row.revision and s.decision is None), None)
    if step and step.approver_id == access.user.id and access.role == (HR if step.role == HR else APPROVER):
        return step
    return None


def can_change(row: HiringRequest, access: RecruitmentAccess) -> bool:
    return row.requester_id == access.user.id or access.role == HR


def allocation(db: Session, row: HiringRequest) -> tuple[int, Decimal]:
    from sqlalchemy import case
    from sqlalchemy.orm import aliased
    from .records import Publication
    approved = aliased(OpeningVersion)
    reserved = case((approved.salary_max > OpeningVersion.salary_max, approved.salary_max),
                    else_=OpeningVersion.salary_max)
    count, budget = db.execute(
        select(
            func.coalesce(func.sum(Opening.target_count), 0),
            func.coalesce(func.sum(Opening.target_count * reserved), 0),
        ).join(
            OpeningVersion,
            (OpeningVersion.opening_id == Opening.id) & (OpeningVersion.version == Opening.current_version),
        ).outerjoin(Publication, Publication.opening_id == Opening.id).outerjoin(
            approved, (approved.opening_id == Opening.id) & (approved.version == Publication.approved_version)
        ).where(Opening.request_id == row.id)
    ).one()
    return count, budget


def request_status(db: Session, row: HiringRequest, access: RecruitmentAccess):
    snapshot = db.get(HiringRequestVersion, (row.id, row.revision))
    return request_read(db, row, snapshot, access)


def request_read(db: Session, row: HiringRequest, snapshot: HiringRequestVersion, access: RecruitmentAccess):
    approvals = approvals_for(db, row)
    count, budget = allocation(db, row)
    return RequestRead(
        **RequestValues.model_validate(snapshot).model_dump(),
        id=row.id, code=f"REQ-{row.id:05d}",
        department_name=snapshot.department_name, designation_name=snapshot.designation_name,
        hiring_manager_name=snapshot.hiring_manager_name, replacement_employee_name=snapshot.replacement_employee_name,
        status=row.status, revision=row.revision, version=row.version,
        approved_revision=row.approved_revision,
        can_cancel=can_change(row, access) and row.status in ("DRAFT", "RETURNED", "PENDING"),
        can_reopen=access.user.id == access.tenant.hr_approver_id and row.status in ("REJECTED", "CANCELLED"),
        can_amend=can_change(row, access) and access.user.id != access.tenant.hr_approver_id and (row.status=="APPROVED" or
                   (row.approved_revision is not None and row.status in ("DRAFT","RETURNED"))),
        can_edit=can_change(row, access) and not row.approved_revision and row.status in ("DRAFT", "RETURNED"),
        can_submit=can_change(row, access) and row.status == "DRAFT",
        can_decide=assigned_step(row, approvals, access) is not None,
        can_create_opening=(
            access.role == HR and row.status == "APPROVED"
            and count < snapshot.headcount and budget + snapshot.salary_min <= snapshot.annual_budget
        ),
        approvals=approvals, allocated_count=count, allocated_budget=budget,
    )


def record(db: Session, access: RecruitmentAccess, action: str, entity: str, entity_id: int, details: dict):
    audit.record(
        db, access.user, f"recruitment.{action}", entity_type=entity, entity_id=entity_id,
        summary={"hiring_request": f"Hiring request #{entity_id}: {action.replace('_', ' ')}",
                 "job_opening": f"Vacancy #{entity_id}: draft created"}[entity],
        details={"tenant_id": access.tenant.id, **details},
    )


def commit(db: Session):
    try:
        db.commit()
    except (IntegrityError, StaleDataError) as exc:
        db.rollback()
        raise HTTPException(409, "The record changed or conflicts with an existing record. Refresh and try again.") from exc


def change_request(db, access, row, data):
    from .common import log, require, alert
    current = request_status(db, row, access)
    allowed = {"AMEND": current.can_amend, "CANCEL": current.can_cancel, "REOPEN": current.can_reopen}
    require(allowed[data.action], "This request action is unavailable.", 403)
    if data.action == "CANCEL":
        log(db, row.tenant_id, access.user, "request", row.id, "CANCELLED", data.reason)
        row.status = "CANCELLED"
        if row.approved_revision:
            row.revision, row.status = row.approved_revision, "APPROVED"
        row.version += 1
        alert(db, row.tenant_id, "Hiring request revision cancelled", [row.requester_id])
        commit(db)
        return request_status(db, row, access)
    values = current.model_dump(include=set(RequestValues.model_fields))
    if data.action == "AMEND":
        require(data.headcount and data.annual_budget is not None, "Specify headcount and annual budget.", 422)
        approved = db.get(HiringRequestVersion, (row.id, row.approved_revision or row.revision))
        require(data.headcount >= approved.headcount and data.annual_budget >= approved.annual_budget,
                "An increase cannot reduce approved headcount or budget.", 422)
        require(data.headcount > approved.headcount or data.annual_budget > approved.annual_budget,
                "Enter an increased headcount or budget.", 422)
        values.update(headcount=data.headcount, annual_budget=data.annual_budget, justification=data.reason)
        row.approved_revision = approved.revision
    require(values["annual_budget"] >= values["headcount"] * values["salary_min"],
            "Budget must cover the minimum salary for all positions.", 422)
    log(db, row.tenant_id, access.user, "request", row.id, data.action, data.reason)
    if data.action == "REOPEN":
        row.status = "RETURNED"
        row.version += 1
        commit(db)
        return request_status(db, row, access)
    return save_request(db, access, RequestValues(**values), row, transition=True)


def save_request(db: Session, access: RecruitmentAccess, values: RequestValues, row: HiringRequest | None = None,
                 *, transition=False):
    if access.role not in (HR, MANAGER) or (row is not None and not can_change(row, access)):
        raise HTTPException(403, "Only a recruiter or the hiring request author may save this request.")
    if row is not None and not transition and (row.approved_revision or row.status not in ("DRAFT", "RETURNED")):
        raise HTTPException(409, "Only a draft or returned hiring request may be revised.")
    organisation = validate_request(db, access, values)
    action = "request_create"
    if row is None:
        row = HiringRequest(tenant_id=access.tenant.id, requester_id=access.user.id)
        db.add(row)
        db.flush()
    else:
        row.revision = 1 + db.scalar(select(func.max(HiringRequestVersion.revision)).where(HiringRequestVersion.request_id == row.id))
        row.version += 1
        row.status = "DRAFT"
        action = "request_revise"
    snapshot = HiringRequestVersion(
        author_id=access.user.id, request_id=row.id, revision=row.revision, tenant_id=row.tenant_id,
        **values.model_dump(exclude={"version"}), **organisation,
    )
    db.add(snapshot)
    record(db, access, action, "hiring_request", row.id, {"revision": row.revision})
    commit(db)
    return request_status(db, row, access)


def validate_approvers(db, tenant, chain, excluded):
    """Check each frozen approval step against current HRMS membership and maker separation."""
    seen = set()
    for role, user_id, member_role in chain:
        member = db.get(RecruitmentMember, (tenant.id, user_id)) if user_id else None
        user = db.get(AdminUser, user_id) if user_id else None
        if (not member or member.role != member_role or not user or not user.is_active
                or user.must_change_password or (member_role == HR and user.role != ROLE_HR)):
            raise HTTPException(409, f"The {role.lower()} approval step needs an active, eligible approver.")
        if user_id in excluded or user_id in seen:
            raise HTTPException(409, "Choose independent approvers distinct from the maker and hiring manager.")
        seen.add(user_id)


def submit_request(db: Session, access: RecruitmentAccess, row: HiringRequest):
    if not can_change(row, access):
        raise HTTPException(403, "Only a recruiter or the hiring request author may submit this request.")
    if row.status != "DRAFT":
        raise HTTPException(409, "Only a draft hiring request may be submitted.")
    snapshot = db.get(HiringRequestVersion, (row.id, row.revision))
    organisation = validate_request(db, access, RequestValues.model_validate(snapshot))
    if any(value != getattr(snapshot, field) for field, value in organisation.items()):
        raise HTTPException(409, "The organisation details changed. Save a new revision before submitting.")
    tenant = access.tenant
    try:
        route = company_approval_steps(REQUEST_HIRING, hr_id=tenant.hr_approver_id,
                                       chain=tenant.approval_chain, manager_id=tenant.manager_approver_id,
                                       finance_id=tenant.finance_approver_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    chain = [(role, uid, HR if role == HR else APPROVER) for role, uid in route]
    validate_approvers(db, tenant, chain, {row.requester_id, snapshot.hiring_manager_id, snapshot.author_id})
    steps = []
    for sequence, (role, user_id, member_role) in enumerate(chain, 1):
        steps.append(HiringApproval(
            request_id=row.id, revision=row.revision, sequence=sequence,
            approver_id=user_id, role=role, policy_version=tenant.policy_version,
        ))
    from .common import alert
    db.add_all(steps)
    alert(db, tenant.id, "Hiring request awaiting approval", [steps[0].approver_id])
    row.status = "PENDING"
    row.version += 1
    record(db, access, "request_submit", "hiring_request", row.id, {"revision": row.revision})
    commit(db)
    return request_status(db, row, access)


def decide_request(db: Session, access: RecruitmentAccess, row: HiringRequest, payload: DecisionInput):
    if row.status != "PENDING":
        raise HTTPException(409, "This hiring request is no longer awaiting a decision.")
    approvals = approvals_for(db, row)
    step = assigned_step(row, approvals, access)
    if step is None:
        raise HTTPException(403, "Only the assigned approver for the current step may decide.")
    step.decided_at = datetime.now(timezone.utc)
    step.decision = payload.decision
    step.reason = payload.reason or None
    awaiting = any(a.revision == row.revision and a.decision is None for a in approvals)
    if payload.decision != "APPROVED" or not awaiting:
        row.status = payload.decision
    row.version += 1
    from .common import alert
    if row.status == "PENDING":
        next_step = min((a for a in approvals if a.revision == row.revision and a.decision is None),
                        key=lambda a: a.sequence)
        alert(db, row.tenant_id, "Hiring request awaiting approval", [next_step.approver_id])
    else:
        alert(db, row.tenant_id, "Hiring request " + row.status.lower(), [row.requester_id])
    record(db, access, "request_decide", "hiring_request", row.id, {
        "revision": row.revision, "step": step.sequence, "decision": step.decision,
    })
    if row.status == "APPROVED":
        row.approved_revision = row.revision
    elif row.status == "REJECTED" and row.approved_revision:
        row.revision, row.status = row.approved_revision, "APPROVED"
    commit(db)
    return request_status(db, row, access)


def opening_read(opening: Opening, revision: OpeningVersion):
    return OpeningRead(
        **OpeningValues.model_validate(revision).model_dump(),
        version=revision.version, currency=revision.currency,
        id=opening.id, code=f"JOB-{opening.id:05d}", slug=opening.slug, request_id=opening.request_id,
        request_revision=opening.request_revision, target_count=opening.target_count,
        filled_count=opening.filled_count, status=opening.status,
    )


def create_opening(db: Session, access: RecruitmentAccess, payload: OpeningCreate):
    access.require_hr()
    row = find_request(db, access, payload.request_id, payload.request_version)
    if row.status != "APPROVED":
        raise HTTPException(409, "Approve the hiring request before creating a draft vacancy.")
    snapshot = db.get(HiringRequestVersion, (row.id, row.revision))
    used_count, used_budget = allocation(db, row)
    if used_count + payload.target_count > snapshot.headcount:
        raise HTTPException(409, "The vacancy would exceed the approved headcount.")
    if used_budget + payload.target_count * payload.salary_max > snapshot.annual_budget:
        raise HTTPException(409, "The vacancy would exceed the approved annual budget.")
    if payload.salary_min < snapshot.salary_min or payload.salary_max > snapshot.salary_max:
        raise HTTPException(422, "Keep the vacancy salary within the approved range.")
    if payload.employment_type != snapshot.employment_type:
        raise HTTPException(422, "Use the employment type on the approved hiring request.")
    if payload.deadline < date.today():
        raise HTTPException(422, "The application deadline must be today or later.")
    if db.scalar(select(Opening.id).where(Opening.tenant_id == row.tenant_id, Opening.slug == payload.slug)):
        raise HTTPException(409, "This vacancy URL slug is already in use.")
    opening = Opening(
        tenant_id=row.tenant_id, request_id=row.id, request_revision=row.revision,
        assigned_recruiter_id=access.user.id, slug=payload.slug, target_count=payload.target_count,
    )
    # Update the optimistic version alongside the allocation, including on
    # databases that ignore row locks.
    row.version += 1
    db.add(opening)
    try:
        db.flush()
    except (IntegrityError, StaleDataError) as exc:
        db.rollback()
        raise HTTPException(409, "The vacancy allocation changed. Refresh and try again.") from exc
    revision = OpeningVersion(
        opening_id=opening.id, version=1, currency=snapshot.currency, target_count=payload.target_count,
        **payload.model_dump(exclude={"request_id", "request_version", "target_count", "slug"}),
    )
    db.add(revision)
    record(db, access, "opening_create", "job_opening", opening.id, {"request_id": row.id, "revision": row.revision})
    commit(db)
    return opening_read(opening, revision)
