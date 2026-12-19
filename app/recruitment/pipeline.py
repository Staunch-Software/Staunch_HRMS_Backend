import json
from datetime import timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import select

from app.models.leave import LeaveApplication, STATUS_APPROVED
from .api import Access, Db
from .common import (admin, available, alert, application, company_config, finish, found, lock_company, log, now, owned,
                     require, send, staff, utc)
from .models import HiringRequestVersion, Opening
from .records import Activity, Application, Assignment, Candidate, Interview, Document, Submission
from .schemas import Label, OptionalText, RequiredText
from .files import READABLE

router = APIRouter()
OUTCOMES = ("WITHDRAWN", "REJECTED")
IN_PROGRESS = ("SCHEDULED", "CONFIRMED", "RESCHEDULED")


def transitions(app):
    if not app.active or app.stage in ("OFFER", "ACCEPTED", "PREJOIN"):
        return []
    stages = ["APPLIED", *app.pipeline, "INTERVIEW", "SELECTED"]
    if app.stage == "HOLD":
        return [*stages[:-1], *OUTCOMES]
    following = stages[stages.index(app.stage) + 1:][:1]
    return [*following, "HOLD", *OUTCOMES]


def timeline(db, tenant_id, kind, object_id):
    return [dict(action=e.action, reason=e.reason, at=e.created_at, actor=e.actor_id) for e in
            db.scalars(select(Activity).where(Activity.tenant_id == tenant_id, Activity.kind == kind,
                       Activity.object_id == object_id).order_by(Activity.id))]


def plan_for(db, app):
    job = owned(db, Opening, app.tenant_id, app.opening_id)
    req = found(db.get(HiringRequestVersion, (job.request_id, job.request_revision)))
    options = [r for r in company_config(db, app.tenant_id).rounds if r.department_id == req.department_id]
    chosen = [r for r in options if r.designation_id == req.designation_id] or [
        r for r in options if r.designation_id is None]
    return [r.model_dump() for r in sorted(chosen, key=lambda r: r.number)]


@router.get("/applications")
def applications(db: Db, access: Access, opening_id: int | None = None):
    access.require_hr()
    query = select(Application, Candidate, Opening).join(Candidate, Candidate.id == Application.candidate_id).join(
        Opening, Opening.id == Application.opening_id).where(Application.tenant_id == access.tenant.id,
        Candidate.tenant_id == access.tenant.id, Opening.tenant_id == access.tenant.id, Candidate.erased.is_(False))
    if opening_id:
        query = query.where(Application.opening_id == opening_id)
    resumes = {}
    for cid, doc_id in db.execute(select(Submission.candidate_id, Document.id).join(
            Document, Document.submission_id == Submission.id).where(Submission.tenant_id == access.tenant.id,
            Document.tenant_id == access.tenant.id, Document.field == "Resume",
            Document.status.in_(READABLE)).order_by(Document.id)):
        resumes[cid] = doc_id
    return [dict(id=app.id, candidate_id=person.id, name=person.name, opening_id=job.id, job=job.slug,
                 version=app.version, stage=app.stage, source=app.first_source, moves=transitions(app),
                 owner_id=app.owner_id, tags=json.loads(person.details).get("tags", []),
                 resume_id=resumes.get(person.id), plan=app.interview_plan or [],
                 can_reopen=app.stage in OUTCOMES and not app.active and access.user.id == access.tenant.hr_approver_id,
                 history=timeline(db, job.tenant_id, "application", app.id))
            for app, person, job in db.execute(query.order_by(Application.id.desc()))]


@router.get("/manager-applications")
def assigned_candidates(db: Db, access: Access):
    from app.models.org import Department
    from .service import department_scope
    require(access.role == "MANAGER", "Manager access required.", 403)
    departments = department_scope(access).with_only_columns(Department.id)
    query = (select(Application, Candidate, Opening)
             .join(Candidate, Candidate.id == Application.candidate_id)
             .join(Opening, Opening.id == Application.opening_id)
             .join(HiringRequestVersion, (HiringRequestVersion.request_id == Opening.request_id)
                   & (HiringRequestVersion.revision == Opening.request_revision))
             .where(Application.tenant_id == access.tenant.id, Candidate.erased.is_(False),
                    HiringRequestVersion.hiring_manager_id == access.user.id,
                    HiringRequestVersion.department_id.in_(departments)))
    results = []
    for app, person, job in db.execute(query):
        comments = []
        for meeting in db.scalars(select(Interview).where(Interview.application_id == app.id)):
            scores = assigned(db, meeting)
            if any(a.user_id == access.user.id and not a.feedback for a in scores):
                continue
            comments.extend(dict(round=meeting.title, **json.loads(a.feedback)) for a in scores if a.feedback)
        results.append(dict(id=app.id, candidate=person.name, stage=app.stage, vacancy=job.slug, feedback=comments))
    return results


class Move(BaseModel):
    version: int
    stage: Label
    reason: OptionalText = ""


@router.post("/applications/{app_id}/move")
def move(app_id: int, data: Move, db: Db, access: Access):
    lock_company(db, access.tenant.id)
    app = application(db, access, app_id, data.version)
    change_stage(db, access, app, data)
    return finish(db)


def change_stage(db, access, app, data):
    if data.stage == "REOPEN":
        admin(access)
        require(not app.active and app.stage in OUTCOMES and data.reason, "Record a reason to reopen a closed application.")
        available(db, owned(db, Opening, app.tenant_id, app.opening_id, True))
        newer = db.scalar(select(Application.id).where(Application.tenant_id == app.tenant_id,
            Application.opening_id == app.opening_id, Application.candidate_id == app.candidate_id,
            Application.id > app.id))
        require(not newer, "A newer application already exists.")
        app.active, app.stage = True, "APPLIED"
        log(db, app.tenant_id, access.user, "application", app.id, "REOPENED", data.reason)
        return
    require(data.stage in transitions(app), "This move is unavailable.")
    if data.stage in (*OUTCOMES, "HOLD"):
        require(data.reason, "Add a reason.", 422)
    if data.stage == "INTERVIEW" and app.interview_plan is None:
        app.interview_plan = plan_for(db, app)
    if data.stage == "SELECTED":
        rounds = db.scalars(select(Interview).where(Interview.application_id == app.id,
                            Interview.status != "CANCELLED")).all()
        required = {r["number"] for r in app.interview_plan or []}
        complete = rounds and all(r.status == "DONE" for r in rounds) and required <= {r.round_number for r in rounds}
        missing = db.scalar(select(Assignment.user_id).join(Interview).where(
            Interview.application_id == app.id, Interview.status == "DONE", Assignment.feedback.is_(None)))
        if not complete or missing:
            require(access.user.id == access.tenant.hr_approver_id and data.reason,
                    "Complete interviews and feedback or record an administrator override.")
    app.stage = data.stage
    app.active = data.stage not in OUTCOMES
    if not app.active:
        person = owned(db, Candidate, app.tenant_id, app.candidate_id)
        send(db, app.tenant_id, person, "Application update", "Your application has been closed. Please contact HR with any questions.")
    log(db, app.tenant_id, access.user, "application", app.id, app.stage, data.reason)


class Target(BaseModel):
    id: int
    version: int


class BatchAction(BaseModel):
    records: list[Target] = Field(min_length=1, max_length=100)
    action: Literal["ASSIGN", "NOTE", "MOVE", "TAG", "UNTAG"]
    value: Label | None = None
    reason: OptionalText = ""
    owner_id: int | None = None


def annotate(db, access, person, data):
    require(not person.erased, "Candidate unavailable.")
    details = json.loads(person.details)
    tags = details.get("tags", [])
    if data.action == "NOTE":
        require(data.reason, "Enter a note.", 422)
    else:
        require(data.value and len(data.value) <= 50, "Enter a tag of up to 50 characters.", 422)
        tags = [t for t in tags if t.casefold() != data.value.casefold()]
        if data.action == "TAG":
            tags.append(data.value)
        require(len(tags) <= 30, "Use up to 30 tags.")
        details["tags"] = tags
        person.details = json.dumps(details)
    person.version += 1
    log(db, person.tenant_id, access.user, "candidate", person.id, data.action,
        data.reason if data.action == "NOTE" else data.value)


@router.post("/bulk/{scope}")
def bulk(scope: Literal["applications", "candidates"], data: BatchAction, db: Db, access: Access):
    access.require_hr()
    tid = lock_company(db, access.tenant.id).id
    require(len(set(t.id for t in data.records)) == len(data.records), "Duplicate selection.", 422)
    require(scope == "applications" or data.action in ("TAG", "UNTAG", "NOTE"), "Choose applications first.", 422)
    if data.action == "ASSIGN":
        require(data.owner_id in {s.id for s in staff(db, tid, ["HR"]) if s.role == "HR"},
                "Choose an active company recruiter.", 422)
    if data.action == "MOVE":
        require(data.value and data.value != "REOPEN", "Choose a stage.", 422)
    results = []
    annotated = set()
    for target in data.records:
        try:
            with db.begin_nested():
                if scope == "candidates":
                    person = owned(db, Candidate, tid, target.id, True)
                    require(target.version == person.version, "Candidate changed. Refresh and try again.")
                    annotate(db, access, person, data)
                else:
                    app = application(db, access, target.id, target.version)
                    if data.action == "MOVE":
                        change_stage(db, access, app, Move(version=target.version, stage=data.value, reason=data.reason))
                    elif data.action == "ASSIGN":
                        require(app.active, "Application is closed.")
                        app.owner_id = data.owner_id
                        app.version += 1
                        log(db, tid, access.user, "application", app.id, "ASSIGNED", str(data.owner_id))
                    elif app.candidate_id not in annotated:
                        annotate(db, access, owned(db, Candidate, tid, app.candidate_id, True), data)
                        annotated.add(app.candidate_id)
            results.append(dict(id=target.id, status="Updated"))
        except HTTPException as exc:
            results.append(dict(id=target.id, status=exc.detail))
    finish(db)
    return results


class Schedule(BaseModel):
    starts_at: AwareDatetime
    minutes: int = Field(ge=10, le=480)
    zone: Label = "Asia/Kolkata"
    mode: Literal["OFFICE", "PHONE", "VIRTUAL"]
    location: Label
    override: OptionalText = ""


class Round(Schedule):
    title: Label
    round_number: int | None = Field(None, ge=1, le=30)
    rating_max: int = Field(5, ge=2, le=10)
    interviewers: list[int] = Field(min_length=1, max_length=15)
    criteria: list[Label] | None = Field(None, min_length=1, max_length=20)


def schedule(db, access, row, data, users):
    try:
        zone = ZoneInfo(data.zone)
    except (ZoneInfoNotFoundError, ValueError):
        require(False, "Choose a valid timezone.", 422)
    require(data.starts_at > now(), "Select a future interview time.", 422)
    if data.mode == "VIRTUAL":
        require(data.location.startswith("https://"), "Enter an HTTPS meeting URL.", 422)
    ends = data.starts_at + timedelta(minutes=data.minutes)
    members = {u.id: u for u in staff(db, access.tenant.id) if u.employee_id and u.employee.status == "Active"}
    require(set(users) <= members.keys(), "Choose active interviewers from this company.", 422)
    conflict = db.scalar(select(Assignment.interview_id).join(Interview).where(
        Assignment.user_id.in_(users), Interview.id != row.id, Interview.status.in_(IN_PROGRESS),
        Interview.starts_at < ends, Interview.ends_at > data.starts_at))
    leave = db.scalar(select(LeaveApplication.id).where(
        LeaveApplication.employee_id.in_([members[i].employee_id for i in users]),
        LeaveApplication.status == STATUS_APPROVED, LeaveApplication.from_date <= ends.astimezone(zone).date(),
        LeaveApplication.to_date >= data.starts_at.astimezone(zone).date()))
    if conflict or leave:
        require(data.override and access.user.id == access.tenant.hr_approver_id,
                "Interviewer on leave or scheduled elsewhere. Choose another time or enter an administrator override.")
    row.starts_at, row.ends_at = data.starts_at, ends
    row.zone, row.mode, row.location = data.zone, data.mode, data.location


def inform(db, access, app, row, users):
    person = owned(db, Candidate, app.tenant_id, app.candidate_id)
    alert(db, app.tenant_id, "Interview schedule updated", users)
    when = utc(row.starts_at).astimezone(ZoneInfo(row.zone)).strftime("%d %b %Y %H:%M %Z")
    send(db, app.tenant_id, person, "Interview update",
         f"{access.tenant.name}\n{row.title} · {row.status}\n{when}\n{row.mode} · {row.location}")


@router.post("/applications/{app_id}/interviews")
def add_round(app_id: int, data: Round, db: Db, access: Access):
    lock_company(db, access.tenant.id)
    app = application(db, access, app_id)
    require(app.active and app.stage == "INTERVIEW", "Move the application to Interview first.")
    row = Interview(application_id=app_id, title=data.title, criteria=data.criteria or company_config(db, app.tenant_id).criteria)
    row.rating_max = data.rating_max
    if data.round_number:
        template = found(next((r for r in app.interview_plan or [] if r["number"] == data.round_number), None))
        require(not db.scalar(select(Interview.id).where(Interview.application_id == app.id,
                Interview.round_number == data.round_number, Interview.status != "CANCELLED")),
                "This round is already scheduled.")
        require(data.mode == template["mode"] and data.title == template["title"], "Refresh the interview plan.")
        row.criteria, row.rating_max, row.round_number = template["criteria"], template["rating_max"], template["number"]
    users = sorted(set(data.interviewers))
    require(len(set(row.criteria)) == len(row.criteria), "Use unique criteria.", 422)
    schedule(db, access, row, data, users)
    db.add(row)
    db.flush()
    db.add_all([Assignment(interview_id=row.id, user_id=i) for i in users])
    log(db, app.tenant_id, access.user, "interview", row.id, "SCHEDULED", data.override)
    inform(db, access, app, row, users)
    return finish(db)


def interviews_for(tenant_id):
    return select(Interview).join(Application).where(Application.tenant_id == tenant_id)


def assigned(db, row):
    return db.scalars(select(Assignment).where(Assignment.interview_id == row.id)).all()


@router.get("/interviews")
def interviews(db: Db, access: Access, mine: bool = False):
    query = interviews_for(access.tenant.id)
    if mine or access.role != "HR":
        query = query.join(Assignment).where(Assignment.user_id == access.user.id)
    results = []
    for row in db.scalars(query.order_by(Interview.starts_at.desc())):
        app = db.get(Application, row.application_id)
        person = owned(db, Candidate, app.tenant_id, app.candidate_id)
        if person.erased:
            continue
        assignments = assigned(db, row)
        own = next((a for a in assignments if a.user_id == access.user.id), None)
        visible = bool(own.feedback) if own else access.role == "HR"
        results.append(dict(id=row.id, version=row.version, application_id=app.id, name=person.name,
            title=row.title, starts_at=row.starts_at, ends_at=row.ends_at, mode=row.mode, zone=row.zone,
            location=row.location, criteria=row.criteria, status=row.status, rating_max=row.rating_max or 5,
            round_number=row.round_number, can_revise=bool(own and own.feedback and row.status == "DONE"
                                                          and app.stage == "INTERVIEW"),
            own_score=json.loads(own.feedback) if own and own.feedback else None,
            revisions=len(json.loads(own.revisions or "[]")) if own else 0,
            can_score=bool(own and not own.feedback and row.status == "DONE" and app.stage == "INTERVIEW"),
            scores=[dict(user_id=a.user_id, feedback=json.loads(a.feedback) if visible and a.feedback else None)
                    for a in assignments]))
    return results


class RoundAction(BaseModel):
    version: int
    action: Literal["CONFIRMED", "RESCHEDULED", "CANCELLED", "DONE", "NO_SHOW"]
    reason: OptionalText = ""
    schedule: Schedule | None = None


@router.post("/interviews/{round_id}")
def update(round_id: int, data: RoundAction, db: Db, access: Access):
    access.require_hr()
    lock_company(db, access.tenant.id)
    row = found(db.scalar(interviews_for(access.tenant.id).where(Interview.id == round_id).with_for_update()))
    require(row.status in IN_PROGRESS and row.version == data.version, "Interview changed or already completed.")
    app = application(db, access, row.application_id)
    require(app.stage == "INTERVIEW" or data.action == "CANCELLED", "Application is no longer interviewing.")
    users = [a.user_id for a in assigned(db, row)]
    reason = data.reason
    if data.action == "RESCHEDULED":
        require(data.schedule, "Provide a new time.", 422)
        reason = f"Previous time {row.starts_at.isoformat()} {data.schedule.override}"
        schedule(db, access, row, data.schedule, users)
    if data.action in ("CANCELLED", "NO_SHOW"):
        require(data.reason, "A reason is required.", 422)
    if data.action in ("DONE", "NO_SHOW"):
        require(utc(row.starts_at) <= now(), "The interview has not started.")
    row.status = data.action
    log(db, app.tenant_id, access.user, "interview", row.id, data.action, reason)
    if data.action in ("RESCHEDULED", "CANCELLED"):
        inform(db, access, app, row, users)
    return finish(db)


class Score(BaseModel):
    revision: int | None = None
    reason: OptionalText = ""
    ratings: dict[str, int]
    comments: RequiredText
    recommendation: Literal["Strong yes", "Yes", "No", "Strong no"]


@router.post("/interviews/{round_id}/feedback")
def feedback(round_id: int, data: Score, db: Db, access: Access):
    lock_company(db, access.tenant.id)
    row = found(db.scalar(interviews_for(access.tenant.id).where(Interview.id == round_id)))
    assignment = found(db.get(Assignment, (round_id, access.user.id)))
    require(row.status == "DONE" and
            db.get(Application, row.application_id).stage == "INTERVIEW", "Feedback unavailable.")
    maximum = row.rating_max or 5
    require(set(data.ratings) == set(row.criteria) and all(1 <= s <= maximum for s in data.ratings.values()),
            f"Score all criteria from 1 to {maximum}.", 422)
    action = "FEEDBACK"
    if assignment.feedback:
        prior = json.loads(assignment.revisions or "[]")
        require(data.revision == len(prior) and data.reason, "Record a revision reason and refresh the scorecard.")
        prior.append(dict(score=json.loads(assignment.feedback), reason=data.reason, at=now().isoformat()))
        assignment.revisions = json.dumps(prior)
        action = "FEEDBACK_REVISED"
    assignment.feedback = data.model_dump_json(exclude={"reason", "revision"})
    log(db, access.tenant.id, access.user, "interview", row.id, action, data.reason)
    alert(db, access.tenant.id, "Interview feedback submitted")
    return finish(db)
