"""The 12-stage progress tracker, derived entirely from stored records
(request, exit checklist, final settlement, letters). Nothing is hardcoded."""
from datetime import date, datetime, time, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.models.final_settlement import FS_APPROVED, FS_DRAFT, FS_PAID, FS_PENDING_APPROVAL
from app.models.resignation import (
    CAT_ACCESS,
    CAT_ASSET,
    CAT_HANDOVER,
    CAT_WORK,
    DOC_TYPES,
    DS_DRAFT,
    DS_PENDING_HR,
    DS_PENDING_MANAGER,
    DS_PUBLISHED,
    DS_REJECTED_BY_HR,
    DS_REJECTED_BY_MANAGER,
    ITEM_DONE,
    RS_EXIT_COMPLETED,
    RS_HR_APPROVED,
    RS_PENDING_HR,
    RS_PENDING_MANAGER,
    RS_REJECTED_BY_HR,
    RS_REJECTED_BY_MANAGER,
    RS_WITHDRAWN,
    STEP_APPROVED,
    STEP_SKIPPED,
    ResignationRequest,
)
from app.services.resignation import workflow as flow

COMPLETED, ACTIVE, WAITING, REJECTED, NOT_STARTED, SKIPPED = (
    "COMPLETED", "ACTIVE", "WAITING", "REJECTED", "NOT_STARTED", "SKIPPED")

STAGE_LABELS = (
    ("submitted", "Resignation Submitted"),
    ("manager_approval", "Manager Approval"),
    ("hr_approval", "HR Approval"),
    ("notice_period", "Notice Period"),
    ("handover", "Handover"),
    ("asset_clearance", "Asset Clearance"),
    ("final_settlement", "Final Settlement"),
    ("document_generation", "Document Generation"),
    ("manager_document_approval", "Manager Document Approval"),
    ("hr_document_approval", "HR Document Approval"),
    ("documents_published", "Documents Published"),
    ("exit_completed", "Exit Completed"),
)


def _day(value: Optional[date]) -> str:
    return value.strftime("%d %b %Y") if value else "-"


def _end_of_day(day: date) -> datetime:
    return datetime.combine(day, time(23, 59), tzinfo=timezone.utc)


def _stage(key: str, status: str, completed_at=None, actor=None, remarks=None, detail=None) -> dict:
    return {"key": key, "label": dict(STAGE_LABELS)[key], "status": status, "completed_at": completed_at,
            "actor_name": actor, "remarks": remarks, "detail": detail}


def _items(r: ResignationRequest, categories: tuple) -> list:
    return [i for i in r.exit_items if i.category in categories]


def _checklist_stage(key: str, r: ResignationRequest, categories: tuple, names) -> dict:
    if r.status not in (RS_HR_APPROVED, RS_EXIT_COMPLETED):
        return _stage(key, NOT_STARTED)
    items = _items(r, categories)
    if not items:
        return _stage(key, COMPLETED, detail="No items on the checklist.")
    done = [i for i in items if i.status in ITEM_DONE]
    detail = f"{len(done)} of {len(items)} items done"
    if len(done) == len(items):
        last = max(done, key=lambda i: i.completed_at or datetime.min.replace(tzinfo=timezone.utc))
        return _stage(key, COMPLETED, last.completed_at, names(last.completed_by), last.remarks, detail)
    return _stage(key, ACTIVE if done else WAITING, detail=detail)


def build_stages(db: Session, r: ResignationRequest, names) -> tuple[list[dict], str]:
    """(stages, current stage key). `names(user_id)` resolves a login to a name."""
    today = date.today()
    approved = r.status in (RS_HR_APPROVED, RS_EXIT_COMPLETED)
    stages = []

    submitted = _stage("submitted", COMPLETED, r.created_at, flow.actor_name_for_employee(r.employee),
                       r.comments, f"Request {r.request_no}")
    if r.status == RS_WITHDRAWN:
        submitted["detail"] = f"Request {r.request_no}; withdrawn by the employee on {_day(r.withdrawn_at)}"
        submitted["remarks"] = r.withdrawn_reason or r.comments
    stages.append(submitted)

    # Manager approval
    if r.manager_status == STEP_SKIPPED:
        manager = _stage("manager_approval", SKIPPED, detail="No reporting manager with an active login.")
    elif r.status == RS_PENDING_MANAGER:
        manager = _stage("manager_approval", WAITING, actor=flow.actor_name_for_employee(r.employee.reporting_manager),
                         detail="Waiting for the reporting manager")
    elif r.status == RS_WITHDRAWN and r.manager_action_at is None:
        manager = _stage("manager_approval", NOT_STARTED)
    elif r.status == RS_REJECTED_BY_MANAGER:
        manager = _stage("manager_approval", REJECTED, r.manager_action_at, names(r.manager_action_by),
                         r.manager_remarks)
    else:
        manager = _stage("manager_approval", COMPLETED, r.manager_action_at, names(r.manager_action_by),
                         r.manager_remarks)
    stages.append(manager)

    # HR approval
    if r.status == RS_PENDING_HR:
        hr = _stage("hr_approval", WAITING, detail="Waiting for HR")
    elif r.status == RS_REJECTED_BY_HR:
        hr = _stage("hr_approval", REJECTED, r.hr_action_at, names(r.hr_action_by), r.hr_remarks)
    elif approved:
        hr = _stage("hr_approval", COMPLETED, r.hr_action_at, names(r.hr_action_by), r.hr_remarks,
                    f"Last working day confirmed: {_day(r.confirmed_last_working_day)}")
    else:
        hr = _stage("hr_approval", NOT_STARTED)
    stages.append(hr)

    # Notice period
    if not approved:
        notice = _stage("notice_period", NOT_STARTED)
    else:
        lwd = r.confirmed_last_working_day
        detail = (f"{_day(r.notice_start_date)} to {_day(r.notice_end_date)} ({r.notice_period_days or 0} days); "
                  f"last working day {_day(lwd)}")
        if r.status == RS_EXIT_COMPLETED or (lwd and today > lwd):
            notice = _stage("notice_period", COMPLETED, _end_of_day(lwd) if lwd else None, detail=detail)
        else:
            notice = _stage("notice_period", ACTIVE, detail=detail)
    stages.append(notice)

    stages.append(_checklist_stage("handover", r, (CAT_HANDOVER, CAT_WORK), names))
    stages.append(_checklist_stage("asset_clearance", r, (CAT_ASSET, CAT_ACCESS), names))

    # Final settlement (the existing module; nothing is copied here). Part of Payroll.
    settlement = flow.latest_settlement(db, r.employee_id) if approved else None
    if not flow.settlement_required():
        final = None
    elif settlement is None:
        final = _stage("final_settlement", NOT_STARTED if not approved else WAITING,
                       detail=None if not approved else "HR has not started the final settlement")
    elif settlement.status in (FS_APPROVED, FS_PAID):
        done_at = settlement.approved_at
        final = _stage("final_settlement", COMPLETED, done_at, settlement.approved_by, None,
                       "Paid" if settlement.status == FS_PAID else "Approved")
    elif settlement.status == FS_PENDING_APPROVAL:
        final = _stage("final_settlement", WAITING, actor=settlement.submitted_by, detail="Awaiting approval")
    else:
        final = _stage("final_settlement", ACTIVE, actor=settlement.calculated_by,
                       detail="Draft" if settlement.status == FS_DRAFT else settlement.status)
    if final is not None:
        stages.append(final)

    # Letters
    docs = flow.active_documents(r)
    current = [docs[t] for t in DOC_TYPES if t in docs]
    both = len(current) == len(DOC_TYPES)
    checklist_done = approved and not flow.pending_exit_items(r)
    if not current:
        generation = _stage("document_generation", WAITING if checklist_done else NOT_STARTED,
                            detail="Waiting for HR to generate the letters" if checklist_done else None)
    elif both:
        last = max(current, key=lambda d: d.generated_at or datetime.min.replace(tzinfo=timezone.utc))
        generation = _stage("document_generation", COMPLETED, last.generated_at, names(last.generated_by))
    else:
        generation = _stage("document_generation", ACTIVE, detail="One of the two letters is generated")
    stages.append(generation)

    statuses = [d.status for d in current]
    sent = [d for d in current if d.status != DS_DRAFT]
    if r.manager_status == STEP_SKIPPED:
        mgr_doc = _stage("manager_document_approval", SKIPPED, detail="Manager step does not apply")
    elif not sent:
        mgr_doc = _stage("manager_document_approval", NOT_STARTED)
    elif DS_REJECTED_BY_MANAGER in statuses:
        rejected = next(d for d in current if d.status == DS_REJECTED_BY_MANAGER)
        mgr_doc = _stage("manager_document_approval", REJECTED, rejected.manager_action_at,
                         names(rejected.manager_action_by), rejected.manager_remarks)
    elif DS_PENDING_MANAGER in statuses:
        mgr_doc = _stage("manager_document_approval", WAITING, detail="Waiting for the reporting manager")
    elif both and len(sent) == len(current):
        last = max(current, key=lambda d: d.manager_action_at or datetime.min.replace(tzinfo=timezone.utc))
        mgr_doc = _stage("manager_document_approval", COMPLETED, last.manager_action_at, names(last.manager_action_by),
                         last.manager_remarks)
    else:
        mgr_doc = _stage("manager_document_approval", ACTIVE)
    stages.append(mgr_doc)

    if DS_REJECTED_BY_HR in statuses:
        rejected = next(d for d in current if d.status == DS_REJECTED_BY_HR)
        hr_doc = _stage("hr_document_approval", REJECTED, rejected.hr_action_at, names(rejected.hr_action_by),
                        rejected.hr_remarks)
    elif DS_PENDING_HR in statuses:
        hr_doc = _stage("hr_document_approval", WAITING, detail="Waiting for HR final approval")
    elif both and all(s == DS_PUBLISHED for s in statuses):
        last = max(current, key=lambda d: d.hr_action_at or datetime.min.replace(tzinfo=timezone.utc))
        hr_doc = _stage("hr_document_approval", COMPLETED, last.hr_action_at, names(last.hr_action_by), last.hr_remarks)
    else:
        hr_doc = _stage("hr_document_approval", NOT_STARTED)
    stages.append(hr_doc)

    if both and all(s == DS_PUBLISHED for s in statuses):
        last = max(current, key=lambda d: d.published_at or datetime.min.replace(tzinfo=timezone.utc))
        published = _stage("documents_published", COMPLETED, last.published_at)
    else:
        published = _stage("documents_published", NOT_STARTED)
    stages.append(published)

    if r.status == RS_EXIT_COMPLETED:
        completed = _stage("exit_completed", COMPLETED, r.exit_completed_at, names(r.exit_completed_by), r.exit_remarks)
    elif approved and not flow.exit_blockers(db, r):
        completed = _stage("exit_completed", WAITING, detail="Waiting for HR to complete the exit")
    else:
        completed = _stage("exit_completed", NOT_STARTED)
    stages.append(completed)

    current_key = next((s["key"] for s in stages if s["status"] in (REJECTED, ACTIVE, WAITING)), None)
    if current_key is None:
        done = [s for s in stages if s["status"] in (COMPLETED, SKIPPED)]
        current_key = done[-1]["key"] if done else stages[0]["key"]
    return stages, current_key
