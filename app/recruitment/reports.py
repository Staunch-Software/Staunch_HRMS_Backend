"""Company-scoped recruitment reports. Each application contributes one primary source."""
import io
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from statistics import mean

from fastapi import APIRouter, Response
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel
from sqlalchemy import select

from .api import Access, Db
from .common import admin, finish, found, lock_company, log, now, owned, published, require, utc
from .files import XLSX
from .models import HiringRequestVersion, Opening
from .records import Application, Offer, Prejoin, Publication, Submission
from .schemas import Label, Money
from .settings import authorize

router = APIRouter()


def workbook(name, sheets):
    """Use explicit text cells for all strings, including spreadsheet-like user input."""
    book = Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        widths = {}
        for i, row in enumerate(rows, 1):
            for j, value in enumerate(row, 1):
                if isinstance(value, str):
                    value = re.sub(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]", "", value)[:32767]
                cell = sheet.cell(i, j, value)
                if isinstance(value, str):
                    cell.data_type = "s"
                if i == 1:
                    cell.font = Font(bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", fgColor="155E75")
                widths[j] = max(widths.get(j, 12), min(54, len(str(value or "")) + 4))
        for index, width in widths.items():
            sheet.column_dimensions[get_column_letter(index)].width = width
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
    output = io.BytesIO()
    book.save(output)
    return Response(output.getvalue(), media_type=XLSX, headers={
        "Content-Disposition": f'attachment; filename="{name}.xlsx"', "Cache-Control": "no-store"})


class Spend(BaseModel):
    revision: int
    amount: Money | None
    evidence: Label


@router.put("/openings/{opening_id}/spend")
def spend(opening_id: int, data: Spend, db: Db, access: Access):
    admin(access)
    tid = lock_company(db, access.tenant.id).id
    job = owned(db, Opening, tid, opening_id, True)
    pub = found(db.get(Publication, job.id))
    require(pub.revision == data.revision, "Reload the vacancy before recording costs.")
    currency = published(db, job).currency
    before = pub.confirmed_spend
    pub.confirmed_spend, pub.spend_currency = data.amount, currency
    pub.revision += 1
    log(db, tid, access.user, "opening", job.id, "SPEND_RECORDED",
        f"{currency} {before} to {data.amount} · {data.evidence}")
    return finish(db)


def average_days(durations):
    return round(mean(d.total_seconds() for d in durations) / 86400, 1) if durations else None


def per(amount, total):
    return (amount / total).quantize(Decimal("0.01")) if amount is not None and total else None


@router.get("/reports")
def report(db: Db, access: Access, department_id: int | None = None, location: str = "",
           opening_id: int | None = None, from_date: date | None = None, to_date: date | None = None,
           source: str = "", export: bool = False):
    access.require_hr()
    if export:
        authorize(db, access, "export")
    require(not (from_date and to_date and from_date > to_date), "Check the reporting dates.", 422)
    tid = access.tenant.id
    jobs = db.execute(select(Opening, HiringRequestVersion, Publication).join(HiringRequestVersion,
        (Opening.request_id == HiringRequestVersion.request_id) &
        (Opening.request_revision == HiringRequestVersion.revision)).outerjoin(Publication,
        Publication.opening_id == Opening.id).where(Opening.tenant_id == tid, HiringRequestVersion.tenant_id == tid)
        .order_by(Opening.id)).all()
    selected = {j.id: (j, req, pub) for j, req, pub in jobs
                if (department_id is None or req.department_id == department_id)
                and (opening_id is None or j.id == opening_id) and (not location or req.work_location == location)}
    applications = db.scalars(select(Application).where(Application.tenant_id == tid,
                               Application.opening_id.in_(selected))).all()
    sources = sorted({app.first_source for app in applications})
    totals = Counter(a.opening_id for a in applications)
    cohort = {a.id: a for a in applications if (not source or a.first_source == source)
              and (not from_date or utc(a.created_at).date() >= from_date)
              and (not to_date or utc(a.created_at).date() <= to_date)}
    touches = Counter()
    channels = Counter()
    for app_id, channel, origin in db.execute(select(Submission.application_id, Submission.channel,
            Submission.source).where(Submission.tenant_id == tid, Submission.application_id.in_(cohort))):
        channels[channel] += 1
        touches[origin] += 1
    decisions = db.execute(select(Offer, Prejoin.id).outerjoin(Prejoin, Prejoin.offer_id == Offer.id).where(
        Offer.application_id.in_(cohort), Offer.sent_at.is_not(None)).order_by(Offer.revision)).all()
    # Count the most recent eligible sent revision once per application.
    sent = {o.application_id: (o, pid) for o, pid in decisions
            if pid is not None or o.status in ("SENT", "ACCEPTED", "DECLINED", "EXPIRED")}
    accepted = [o for o, pid in sent.values() if pid is not None or o.status == "ACCEPTED"]
    hire_times = [utc(o.responded_at) - utc(cohort[o.application_id].created_at) for o in accepted if o.responded_at]
    by_job, by_source, departments = defaultdict(list), defaultdict(list), Counter()
    stages = Counter()
    for app in cohort.values():
        by_job[app.opening_id].append(app)
        by_source[app.first_source].append(app)
        stages[app.stage] += 1
    positions, durations = [], []
    for key, (job, req, pub) in selected.items():
        apps = by_job[key]
        filtered = bool(source or from_date or to_date)
        if filtered and not apps:
            continue
        joined = sum(a.stage == "JOINED" for a in apps)
        departments[req.department_name] += job.target_count
        elapsed = None
        if pub and pub.published_at and pub.closed_at and job.target_count == job.filled_count:
            interval = utc(pub.closed_at) - utc(pub.published_at)
            durations.append(interval)
            elapsed = average_days([interval])
        # A vacancy-wide cost cannot be allocated to just part of its applicant pool.
        cost = pub.confirmed_spend if pub and len(apps) == totals[key] else None
        positions.append(dict(vacancy=job.slug, department=req.department_name, location=req.work_location,
            status=job.status, positions=job.target_count, applicants=len(apps), joined=joined, fill_days=elapsed,
            currency=pub.spend_currency if pub and cost is not None else None, spent=cost,
            per_application=per(cost, len(apps)), per_hire=per(cost, joined)))
    summary = {"Vacancies": len(positions), "Positions": sum(departments.values()),
               "Applications": len(cohort), "Unique applicants": len({a.candidate_id for a in cohort.values()}),
               "Joined": stages["JOINED"], "No-shows": stages["NO_SHOW"], "Eligible sent offers": len(sent),
               "Accepted": len(accepted), "Acceptance (%)": round(100 * len(accepted) / len(sent), 1) if sent else None,
               "Days to hire": average_days(hire_times), "Days to fill": average_days(durations)}
    performance = [dict(source=k, applications=len(by_source[k]), joined=sum(a.stage == "JOINED" for a in by_source[k]),
                       submissions=touches[k]) for k in sorted(set(by_source) | set(touches))]
    if export:
        cols = "vacancy department location status positions applicants joined fill_days currency spent per_application per_hire".split()
        sheets = {
            "Overview": [["Measure", "Result"], *summary.items()],
            "Filters": [["Filter", "Value"], ["Department ID", department_id], ["Location", location],
                        ["Vacancy ID", opening_id], ["Source", source], ["Received from UTC", from_date],
                        ["Received to UTC", to_date], ["Generated UTC", now().isoformat()]],
            "Vacancies": [[k.replace("_", " ").title() for k in cols], *[[p[k] for k in cols] for p in positions]],
            "Current stages": [["Stage", "Applications"], *sorted(stages.items())],
            "Sources": [["Source", "Primary applications", "Joined", "Submission events"],
                        *[list(r.values()) for r in performance]],
            "Submission routes": [["Route", "Submission events"], *sorted(channels.items())],
        }
        response = workbook("Recruitment-report", sheets)
        log(db, tid, access.user, "report", tid, "EXPORTED")
        finish(db)
        return response
    return dict(summary=summary, positions=positions, stages=stages, performance=performance, channels=channels,
                sources=sources, locations=sorted({r.work_location for _, r, _ in jobs}),
                jobs=[dict(id=j.id, name=j.slug) for j, _, _ in jobs])
