"""Provision a Recruitment company against an existing HRMS installation."""
import argparse
import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.db import SessionLocal
from app.recruitment.cli import add_customer_argument, customer_context
from app.models.approval_settings import CHAIN_HR_ONLY, CHAIN_MANAGER_HR
from app.models.org import Department
from app.recruitment.models import RecruitmentDepartment, RecruitmentMember, RecruitmentTenant
from app.models.user import AdminUser, ROLE_HR
from app.recruitment.service import APPROVER, HR, MANAGER


def configure(db, args):
    tenant = db.scalar(select(RecruitmentTenant).where(RecruitmentTenant.slug == args.slug).with_for_update())
    if tenant is not None and args.disable:
        tenant.enabled = False
        db.commit()
        return tenant
    if args.disable:
        raise ValueError("Recruitment company does not exist.")
    if not args.name or not args.department or not args.hr_approver:
        raise ValueError("Supply a company name, at least one department and the HR approver.")
    if len(args.name.strip()) > 150 or not args.name.strip():
        raise ValueError("Enter a company name with up to 150 characters.")

    approvers = [i for i in (args.manager_approver, args.hr_approver, args.finance_approver) if i is not None]
    if len(set(approvers)) != len(approvers):
        raise ValueError("Each approval step needs a different approver.")
    membership = {}
    for role, ids in (
        (HR, {args.hr_approver, *args.recruiter}),
        (MANAGER, set(args.manager)),
        ("INTERVIEWER", set(getattr(args,"interviewer", []))),
        (APPROVER, {i for i in (args.manager_approver, args.finance_approver) if i is not None}),
    ):
        for user_id in ids:
            user = db.get(AdminUser, user_id)
            if user is None or not user.is_active or (role == HR and user.role != ROLE_HR):
                raise ValueError(f"User {user_id} is ineligible for Recruitment role {role}.")
            if role in (MANAGER,"INTERVIEWER") and user.employee_id is None:
                raise ValueError(f"Member {user_id} needs an employee record.")
            if user_id in membership:
                raise ValueError(f"User {user_id} has multiple Recruitment roles in this company.")
            membership[user_id] = role

    departments = set(args.department)
    for department_id in sorted(departments):
        department = db.scalar(select(Department).where(Department.id == department_id).with_for_update())
        if department is None or department.status.lower() != "active":
            raise ValueError(f"Department {department_id} is missing or inactive.")
        existing = db.get(RecruitmentDepartment, department_id)
        if existing and (tenant is None or existing.tenant_id != tenant.id):
            raise ValueError(f"Department {department_id} is assigned to another Recruitment company.")
    chain = CHAIN_MANAGER_HR if args.manager_approver is not None else CHAIN_HR_ONLY
    policy = (chain, args.manager_approver, args.hr_approver, args.finance_approver)
    if tenant is None:
        tenant = RecruitmentTenant(slug=args.slug)
        db.add(tenant)
    elif policy != (tenant.approval_chain, tenant.manager_approver_id, tenant.hr_approver_id, tenant.finance_approver_id):
        tenant.policy_version += 1
    tenant.name = args.name.strip()
    tenant.enabled = True
    tenant.approval_chain, tenant.manager_approver_id, tenant.hr_approver_id, tenant.finance_approver_id = policy
    db.flush()

    # Keep existing department ownership so historic revisions retain their references.
    for department_id in departments:
        if db.get(RecruitmentDepartment, department_id) is None:
            db.add(RecruitmentDepartment(tenant_id=tenant.id, department_id=department_id))
    prior = {
        member.user_id: member
        for member in db.scalars(select(RecruitmentMember).where(RecruitmentMember.tenant_id == tenant.id))
    }
    for user_id, role in membership.items():
        if user_id in prior:
            prior.pop(user_id).role = role
        else:
            db.add(RecruitmentMember(tenant_id=tenant.id, user_id=user_id, role=role))
    if prior:
        from app.recruitment.models import HiringApproval, HiringRequest
        pending = db.scalar(select(HiringApproval.approver_id).join(
            HiringRequest, HiringRequest.id == HiringApproval.request_id
        ).where(
            HiringRequest.tenant_id == tenant.id, HiringRequest.status == "PENDING",
            HiringApproval.revision == HiringRequest.revision, HiringApproval.decision.is_(None),
            HiringApproval.approver_id.in_(prior),
        ).limit(1))
        if pending is not None:
            raise ValueError(f"User {pending} has a pending approval. Resolve it before removing access.")
    from .records import Application, Interview, Assignment, Publication
    from .common import pending_offer_approvers, company_config
    from .models import Opening
    departing = {m.user_id for m in prior.values()}
    if tenant.id and (departing or tenant.hr_approver_id):
        review = db.scalar(select(Publication.opening_id).join(Opening).where(
            Opening.tenant_id == tenant.id, Publication.pending_version.is_not(None),
            Publication.approver_id != tenant.hr_approver_id))
        config = company_config(db, tenant.id)
        eligible = {uid for uid, role in membership.items() if role == HR}
        if config.offer_users is not None:
            eligible &= set(config.offer_users) | {tenant.hr_approver_id}
        proposal = (pending_offer_approvers(db, tenant.id) | set(config.offer_approvers)) - eligible
        assignment = db.scalar(select(Assignment.interview_id).join(Interview).join(Application).where(
            Application.tenant_id == tenant.id, Application.active.is_(True),
            Assignment.user_id.in_(departing), Assignment.feedback.is_(None),
            Interview.status.not_in(("NO_SHOW","CANCELLED"))))
        if review or proposal or assignment:
            raise ValueError("Resolve outstanding vacancy, offer or interview assignments before this membership change.")
    for member in prior.values():
        db.delete(member)
    db.commit()
    return tenant


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug")
    parser.add_argument("--interviewer", type=int, action="append", default=[])
    parser.add_argument("--name")
    parser.add_argument("--disable", action="store_true")
    parser.add_argument("--department", type=int, action="append", default=[])
    parser.add_argument("--manager", type=int, action="append", default=[])
    parser.add_argument("--recruiter", type=int, action="append", default=[])
    parser.add_argument("--hr-approver", type=int)
    parser.add_argument("--manager-approver", type=int)
    parser.add_argument("--finance-approver", type=int)
    add_customer_argument(parser)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.slug) or len(args.slug) > 80:
        parser.error("Use a lowercase company URL slug with at most 80 characters.")
    try:
        with customer_context(parser, args), SessionLocal() as db:
            tenant = configure(db, args)
            print(f"{tenant.name} ({tenant.slug}) {'enabled' if tenant.enabled else 'disabled'}.")
    except ValueError as exc:
        parser.error(str(exc))
    except IntegrityError:
        parser.error("The configuration conflicts with an existing company or membership. Reload and try again.")


if __name__ == "__main__":
    main()
