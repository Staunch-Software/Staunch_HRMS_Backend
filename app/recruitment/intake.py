import json
import re
import secrets
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import or_, select

from app.models.employee import Employee
from app.services.data_imports.common import Column, ImportFileError, read_rows, write_workbook

from .api import Access, Db
from .common import alert, available, finish, found, keyed, lock_company, log, now, owned, require, utc
from .files import READABLE, XLSX, archive_check, file_read, upload
from .models import Opening, RecruitmentDepartment
from .settings import authorize
from .records import Application, Candidate, Document, ImportBatch, Submission
from .schemas import Experience, Label, Money, OptionalText

router = APIRouter()


class Person(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: Label
    email: str = Field("", max_length=254)
    mobile: str = Field("", max_length=30)
    experience: Experience | None = None
    company: OptionalText = ""
    expected_ctc: Money | None = None
    current_ctc: Money | None = None
    notice_days: int | None = Field(None, ge=0, le=730)
    notes: OptionalText = ""
    referral_employee_id: int | None = Field(None, gt=0)
    former_employee_id: int | None = Field(None, gt=0)

    @field_validator("email")
    @classmethod
    def email_valid(cls, value):
        if value and not re.fullmatch(r"[a-zA-Z0-9._%+'-]+@[a-zA-Z0-9.-]+\.[A-Za-z]{2,}", value):
            raise ValueError("Enter a valid email.")
        return value.lower()

    @field_validator("mobile")
    @classmethod
    def phone_valid(cls, value):
        if not value:
            return ""
        value = re.sub(r"[\s().-]", "", value)
        if re.fullmatch(r"[6-9]\d{9}", value):
            value = "+91" + value
        if re.fullmatch(r"91[6-9]\d{9}", value):
            value = "+" + value
        if not re.fullmatch(r"\+[1-9][0-9]{7,14}", value):
            raise ValueError("Use an Indian mobile number or include the country code.")
        return value

    @model_validator(mode="after")
    def contact(self):
        if not self.email and not self.mobile:
            raise ValueError("Provide an email or mobile number.")
        return self


class Entry(Person):
    opening_id: int | None = Field(None, gt=0)
    source: Label = "Manual"


class Manual(Entry):
    key: str = Field(min_length=12, max_length=80)
    confirm_id: int | None = None


class Review(BaseModel):
    decision: Literal["LINK", "DISMISS"]
    candidate_id: int | None = None
    reason: Label


def keys(tenant, person):
    return {name + "_key": keyed(f"{tenant}:{name}:{value}") if value else None
            for name, value in (("email", person.email), ("mobile", person.mobile))}


def matches(db, tenant, person):
    identities = keys(tenant, person)
    query = select(Candidate).where(Candidate.tenant_id == tenant, Candidate.erased.is_(False),
        or_(*(getattr(Candidate, field) == value for field, value in identities.items() if value)))
    return db.scalars(query).all()


def person_read(row):
    return dict(id=row.id, version=row.version, name=row.name, email=row.email, mobile=row.mobile,
                hold=row.hold, **json.loads(row.details))


def check_references(db, tenant_id, person):
    ids = {person.referral_employee_id, person.former_employee_id} - {None}
    if ids:
        valid = db.scalars(select(Employee.id).join(RecruitmentDepartment,
            RecruitmentDepartment.department_id == Employee.department_id).where(
            RecruitmentDepartment.tenant_id == tenant_id, Employee.id.in_(ids)))
        require(ids == set(valid), "Employee reference is outside this company or unavailable.", 422)


def mark_match(event, candidate_id):
    payload = json.loads(event.payload)
    payload["linked_profile"] = candidate_id
    event.payload = json.dumps(payload)


def assign_person(row, person):
    row.name, row.mobile, row.email = person.name, person.mobile, person.email
    tags = json.loads(row.details or "{}").get("tags", [])
    details = person.model_dump(mode="json", include=set(Person.model_fields) - {"name", "email", "mobile"})
    row.details = json.dumps(dict(details, tags=tags))
    for field, value in keys(row.tenant_id, person).items():
        setattr(row, field, value)


def link(db, tenant, event, candidate, actor, config):
    event.candidate_id = candidate.id
    if event.opening_id:
        job = owned(db, Opening, tenant.id, event.opening_id, True)
        available(db, job)
        prior = db.scalar(select(Application).where(Application.tenant_id == tenant.id,
            Application.candidate_id == candidate.id, Application.opening_id == job.id)
            .order_by(Application.id.desc()).limit(1))
        if prior and (prior.active or not config.allow_reapply or prior.stage == "JOINED"):
            event.application_id = prior.id
            event.status = "DUPLICATE"
            return
        first_source = event.source
        if event.channel == "CAREERS":
            touch = json.loads(event.payload).get("extra", {}).get("first_touch", {})
            first_source = touch.get("source") or first_source
        app = Application(tenant_id=tenant.id, opening_id=job.id, candidate_id=candidate.id,
                          owner_id=job.assigned_recruiter_id, first_source=first_source, pipeline=config.stages)
        db.add(app)
        db.flush()
        event.application_id = app.id
        log(db, tenant.id, actor, "application", app.id, "APPLIED")
        alert(db, tenant.id, "New job application")
    event.status = "LINKED"


def ingest(db, tenant, actor, person, key, channel, config, *, confirm=None, extra=None, notice=None):
    prior = db.scalar(select(Submission).where(Submission.tenant_id == tenant.id, Submission.operation_key == key))
    if prior:
        return prior
    check_references(db, tenant.id, person)
    opening_version = None
    if person.opening_id:
        job = owned(db, Opening, tenant.id, person.opening_id, True)
        opening_version = available(db, job).version
    options = matches(db, tenant.id, person)
    event = Submission(tenant_id=tenant.id, operation_key=key, source=person.source, channel=channel,
                       opening_id=person.opening_id, opening_version=opening_version, consent_version=notice,
                       payload=json.dumps(dict(person=person.model_dump(mode="json", include=set(Entry.model_fields)),
                                               extra=extra or {})), status="REVIEW")
    db.add(event)
    if options and confirm is None:
        db.flush()
        alert(db, tenant.id, "Candidate match requires review")
    else:
        if confirm is not None:
            candidate = found(next((c for c in options if c.id == confirm), None))
            mark_match(event, candidate.id)
        else:
            candidate = Candidate(tenant_id=tenant.id)
            assign_person(candidate, person)
            db.add(candidate)
            db.flush()
        link(db, tenant, event, candidate, actor, config)
    db.flush()
    log(db, tenant.id, actor, "submission", event.id, event.status)
    return event


def result(event):
    return dict(id=event.id, candidate_id=event.candidate_id, application_id=event.application_id, status=event.status)


@router.get("/candidates")
def candidates(db: Db, access: Access, candidate_id: int | None = None, q: str = "", offset: int = 0, tag: str = "", source: str = "",
               stage: str = "", opening_id: int | None = None, owner_id: int | None = None,
               experience_min: float | None = None, experience_max: float | None = None, hold: bool | None = None):
    access.require_hr()
    require(offset >= 0, "Invalid page.", 422)
    tid = access.tenant.id
    search = select(Candidate).where(Candidate.tenant_id == tid, Candidate.erased.is_(False))
    if candidate_id is not None:
        search = search.where(Candidate.id == candidate_id)
    if hold is not None:
        search = search.where(Candidate.hold == hold)
    if stage or opening_id or owner_id:
        apps = select(Application.candidate_id).where(Application.tenant_id == tid)
        for col, value in ((Application.opening_id, opening_id), (Application.owner_id, owner_id),
                           (Application.stage, stage), (Application.first_source, source)):
            if value:
                apps = apps.where(col == value)
        search = search.where(Candidate.id.in_(apps))
    elif source:
        search = search.where(Candidate.id.in_(select(Submission.candidate_id).where(
            Submission.tenant_id == tid, Submission.source == source)))
    rows = db.scalars(search.order_by(Candidate.id.desc()).execution_options(yield_per=100))
    items = []
    for row in rows:
        details = json.loads(row.details)
        tags = details.get("tags", [])
        exp = details.get("experience")
        if experience_min is not None and (exp is None or float(exp) < experience_min):
            continue
        if experience_max is not None and (exp is None or float(exp) > experience_max):
            continue
        if tag and tag.casefold() not in {v.casefold() for v in tags}:
            continue
        if q and q.casefold() not in " ".join([row.name, row.email or "", row.mobile or "",
                                               details.get("company", ""), *tags]).casefold():
            continue
        if offset:
            offset -= 1
            continue
        items.append(person_read(row))
        if len(items) == 50:
            break
    if items:
        page = {item["id"]: item for item in items}
        for cid, source_name in db.execute(select(Submission.candidate_id, Submission.source).where(
                Submission.tenant_id == tid, Submission.candidate_id.in_(page)).order_by(Submission.id)):
            page[cid].setdefault("source", source_name)
        for cid, doc_id in db.execute(select(Submission.candidate_id, Document.id).join(
                Document, Document.submission_id == Submission.id).where(Submission.tenant_id == tid,
                Submission.candidate_id.in_(page), Document.tenant_id == tid, Document.field == "Resume",
                Document.status.in_(READABLE)).order_by(Document.id)):
            page[cid]["resume_id"] = doc_id
    return items


@router.get("/candidate-filters")
def candidate_filters(db: Db, access: Access):
    access.require_hr()
    tid = access.tenant.id
    return dict(sources=sorted(db.scalars(select(Submission.source).where(Submission.tenant_id == tid).distinct())),
                stages=sorted(db.scalars(select(Application.stage).where(Application.tenant_id == tid).distinct())),
                vacancies=[dict(id=j.id, name=j.slug, status=j.status) for j in db.scalars(
                    select(Opening).where(Opening.tenant_id == tid).order_by(Opening.slug))])


@router.get("/candidates/{candidate_id}/timeline")
def candidate_timeline(candidate_id: int, db: Db, access: Access):
    from .pipeline import timeline
    access.require_hr()
    tid = access.tenant.id
    person = owned(db, Candidate, tid, candidate_id)
    require(not person.erased, "Candidate unavailable.")
    entries = timeline(db, tid, "candidate", candidate_id)
    for app in db.scalars(select(Application).where(Application.tenant_id == tid,
                           Application.candidate_id == candidate_id)):
        entries.extend(dict(event, application=app.id) for event in timeline(db, tid, "application", app.id))
    return sorted(entries, key=lambda e: e["at"], reverse=True)


@router.post("/candidates")
def create(data: Manual, db: Db, access: Access):
    from .common import company_config
    access.require_hr()
    tenant = lock_company(db, access.tenant.id)
    if data.confirm_id:
        authorize(db, access, "match")
    event = ingest(db, tenant, access.user, data, f"manual:{access.user.id}:{data.key}", "MANUAL",
                   company_config(db, tenant.id), confirm=data.confirm_id)
    response = result(event)
    finish(db)
    return response


@router.put("/candidates/{candidate_id}")
def update(candidate_id: int, data: Person, version: int, db: Db, access: Access):
    access.require_hr()
    lock_company(db, access.tenant.id)
    row = owned(db, Candidate, access.tenant.id, candidate_id, True)
    require(not row.erased and row.version == version, "Candidate changed.")
    require(not any(other.id != row.id for other in matches(db, row.tenant_id, data)), "Review matching contacts first.")
    require(not db.scalar(select(Application.id).where(Application.candidate_id == row.id,
            Application.stage.in_(["OFFER", "ACCEPTED", "PREJOIN", "JOINED"]))), "Contact locked during and after offer processing.")
    check_references(db, row.tenant_id, data)
    assign_person(row, data)
    log(db, row.tenant_id, access.user, "candidate", row.id, "UPDATED")
    return finish(db)


@router.get("/reviews")
def reviews(db: Db, access: Access):
    authorize(db, access, "match")
    events = db.scalars(select(Submission).where(Submission.tenant_id == access.tenant.id,
                        Submission.status == "REVIEW").order_by(Submission.id).limit(100))
    items = []
    for event in events:
        entry = Entry.model_validate(json.loads(event.payload)["person"])
        items.append(dict(id=event.id, person=entry, options=[person_read(c) for c in matches(db, event.tenant_id, entry)]))
    return items


@router.post("/reviews/{event_id}")
def resolve(event_id: int, data: Review, db: Db, access: Access):
    from .common import company_config
    authorize(db, access, "match")
    tenant = lock_company(db, access.tenant.id)
    event = owned(db, Submission, tenant.id, event_id, True)
    require(event.status == "REVIEW", "Review is already complete.")
    if data.decision == "DISMISS":
        event.status = "DISMISSED"
    else:
        entry = Entry.model_validate(json.loads(event.payload)["person"])
        candidate = found(next((c for c in matches(db, tenant.id, entry) if c.id == data.candidate_id), None))
        check_references(db, tenant.id, entry)
        mark_match(event, candidate.id)
        link(db, tenant, event, candidate, access.user, company_config(db, tenant.id))
    log(db, tenant.id, access.user, "submission", event.id, event.status, data.reason)
    return finish(db)


class Separate(BaseModel):
    reason: Label
    email: str = ""
    mobile: str = ""
    candidate_id: int


@router.post("/reviews/{event_id}/separate")
def separate(event_id: int, data: Separate, db: Db, access: Access):
    """Reverse an incorrect contact match without changing an established candidate's details."""
    from .common import company_config
    authorize(db, access, "match")
    tenant = lock_company(db, access.tenant.id)
    event = owned(db, Submission, tenant.id, event_id, True)
    original = owned(db, Candidate, tenant.id, data.candidate_id, True)
    payload = json.loads(event.payload)
    require(event.candidate_id == original.id == payload.get("linked_profile")
            and not original.erased and not original.hold, "This match cannot be separated.")
    try:
        entry = Entry.model_validate(dict(payload["person"], email=data.email, mobile=data.mobile))
    except ValidationError:
        raise HTTPException(422, "Enter a verified, distinct email or mobile.") from None
    check_references(db, tenant.id, entry)
    require(not matches(db, tenant.id, entry), "Provide a distinct verified contact for this person.")
    primary = event.application_id and event.status == "LINKED"
    if primary:
        app = owned(db, Application, tenant.id, event.application_id, True)
        require(app.active and app.stage == "APPLIED" and app.version == 1 and
                not db.scalar(select(Submission.id).where(Submission.application_id == app.id,
                              Submission.id != event.id)), "This application has progressed. Review it with HR.")
    new = Candidate(tenant_id=tenant.id)
    assign_person(new, entry)
    db.add(new)
    db.flush()
    payload.pop("linked_profile")
    event.payload = json.dumps(payload)
    if primary:
        event.candidate_id = app.candidate_id = new.id
        log(db, tenant.id, access.user, "application", app.id, "CORRECTED_MATCH", data.reason)
    else:
        event.application_id = None
        link(db, tenant, event, new, access.user, company_config(db, tenant.id))
    log(db, tenant.id, access.user, "submission", event.id, "SEPARATED", data.reason)
    for person in (original, new):
        log(db, tenant.id, access.user, "candidate", person.id, "SEPARATED",
            f"Submission {event.id} · {original.id} to {new.id} · {data.reason}")
    return finish(db)


@router.post("/candidates/{candidate_id}/resume")
def resume(candidate_id: int, file: UploadFile, db: Db, access: Access):
    access.require_hr()
    person = owned(db, Candidate, access.tenant.id, candidate_id, True)
    require(not person.erased, "Candidate unavailable.")
    event = found(db.scalar(select(Submission).where(Submission.tenant_id == person.tenant_id,
                           Submission.candidate_id == person.id).order_by(Submission.id.desc()).limit(1)))
    doc = upload(db, file, person.tenant_id, "Resume", submission_id=event.id)
    log(db, person.tenant_id, access.user, "candidate", person.id, "RESUME")
    finish(db)
    return file_read(doc)


@router.get("/candidates/{candidate_id}/history")
def history(candidate_id: int, db: Db, access: Access):
    access.require_hr()
    person = owned(db, Candidate, access.tenant.id, candidate_id)
    events = db.scalars(select(Submission).where(Submission.candidate_id == person.id,
                        Submission.tenant_id == person.tenant_id).order_by(Submission.id))
    return [dict(**result(s), source=s.source, channel=s.channel, at=s.created_at,
                 matched=json.loads(s.payload).get("linked_profile") == person.id,
                 answers=json.loads(s.payload).get("extra", {}), files=[file_read(doc) for doc in
                 db.scalars(select(Document).where(Document.submission_id == s.id))]) for s in events]


COLUMNS = [Column(name, name.replace("_", " ").title(), required=name == "name", width=22)
           for name in Entry.model_fields]


@router.get("/import/template")
def template(access: Access):
    access.require_hr()
    content = write_workbook("Candidates v1", COLUMNS, [],
        ["Provide email or mobile for each row. Use a numeric opening ID or leave blank for the candidate pool."], [])
    return Response(content, media_type=XLSX, headers={"Content-Disposition": 'attachment; filename="Candidates-v1.xlsx"'})


@router.post("/import/preview")
def preview(file: UploadFile, db: Db, access: Access):
    access.require_hr()
    raw = file.file.read(10 * 1024 * 1024 + 1)
    archive_check(raw, "xl/workbook.xml")
    try:
        rows, _ = read_rows(raw, COLUMNS)
    except (ImportFileError, ValueError, KeyError):
        raise HTTPException(422, "Check the candidate workbook and headings.") from None
    require(0 < len(rows) <= 1000, "Upload between one and 1,000 rows.", 422)
    plan, seen = [], set()
    for number, values in rows:
        item = {"input": {k: str(v) for k, v in values.items() if v is not None}, "number": number, "name": str(values.get("name") or ""), "action": "INVALID"}
        try:
            person = Entry.model_validate({k: str(v) for k, v in values.items() if v is not None and v != ""})
            check_references(db, access.tenant.id, person)
            if person.opening_id:
                available(db, owned(db, Opening, access.tenant.id, person.opening_id))
            identities = set(keys(access.tenant.id, person).values()) - {None}
            options = matches(db, access.tenant.id, person)
            item.update(person=person.model_dump(mode="json"), options=[p.id for p in options],
                        action="REVIEW" if options or identities & seen else "CREATE")
            item["match_labels"] = {p.id: f"#{p.id} · {p.name} · {p.email or ''} · {p.mobile or ''}" for p in options}
            if item["action"] == "REVIEW":
                item["error"] = "Contact matches an existing candidate" if options else "Repeated contact in workbook"
            seen.update(identities)
        except ValidationError as exc:
            item["error"] = ", ".join(str(err["loc"][0]) if err["loc"] else "Contact" for err in exc.errors())
        except HTTPException as exc:
            item["error"] = exc.detail
        plan.append(item)
    batch = ImportBatch(id=secrets.token_urlsafe(24), tenant_id=access.tenant.id, user_id=access.user.id,
                        expires_at=now() + timedelta(minutes=30), rows=json.dumps(plan))
    db.add(batch)
    finish(db)
    return dict(id=batch.id, rows=[{k: v for k, v in r.items() if k != "input"} for r in plan])


class Selection(BaseModel):
    rows: list[int] = Field(max_length=1000)
    matches: dict[int, int] = {}


@router.post("/import/{batch_id}/commit")
def commit_batch(batch_id: str, data: Selection, db: Db, access: Access):
    from .common import company_config
    access.require_hr()
    tenant = lock_company(db, access.tenant.id)
    batch = found(db.scalar(select(ImportBatch).where(ImportBatch.id == batch_id,
        ImportBatch.tenant_id == tenant.id, ImportBatch.user_id == access.user.id).with_for_update()))
    require(utc(batch.expires_at) > now(), "Import expired. Preview the workbook again.")
    if batch.result:
        return batch.result
    if data.matches:
        authorize(db, access, "match")
    config = company_config(db, tenant.id)
    counts = dict(created=0, matched=0, duplicate=0, review=0, skipped=0, failed=0, errors=[])
    selected = set(data.rows)
    report = []
    for item in json.loads(batch.rows):
        number = item["number"]
        if number not in selected or item["action"] == "INVALID":
            if item["action"] in ("INVALID", "REVIEW"):
                report.append(item)
            counts["skipped"] += 1
            continue
        try:
            with db.begin_nested():
                person = Entry.model_validate(item["person"])
                chosen = data.matches.get(number)
                require(not chosen or chosen in item["options"], "Refresh the matching candidate.")
                event = ingest(db, tenant, access.user, person, f"{batch_id}:{number}", "EXCEL", config, confirm=chosen)
                if event.status == "REVIEW":
                    report.append(dict(item, action="REVIEW", error="Review possible contact match"))
                kind = {"REVIEW": "review", "DUPLICATE": "duplicate"}.get(event.status, "matched" if chosen else "created")
            counts[kind] += 1
        except HTTPException as exc:
            report.append(dict(item, action="FAILED", error=exc.detail))
            counts["failed"] += 1
            counts["errors"].append({"row": number, "reason": exc.detail})
    batch.result = counts
    batch.rows = json.dumps(report)
    log(db, tenant.id, access.user, "import", 0, "COMMIT", key=f"import:{batch.id}")
    finish(db)
    return counts


@router.get("/import/{batch_id}/errors")
def error_report(batch_id: str, db: Db, access: Access):
    from .reports import workbook
    access.require_hr()
    batch = found(db.scalar(select(ImportBatch).where(ImportBatch.id == batch_id,
        ImportBatch.tenant_id == access.tenant.id, ImportBatch.user_id == access.user.id)))
    require(utc(batch.expires_at) > now(), "Import expired. Preview the workbook again.")
    headings = ["Row", "Status", "Reason", *[col.heading for col in COLUMNS]]
    rows = [headings]
    for item in json.loads(batch.rows):
        if item["action"] != "CREATE":
            values = item.get("input", {})
            rows.append([item["number"], item["action"], item.get("error"), *[values.get(k) for k in Entry.model_fields]])
    response = workbook("Recruitment-import-errors", {"Rows requiring review": rows})
    log(db, batch.tenant_id, access.user, "import", 0, "ERROR_DOWNLOAD")
    finish(db)
    return response
