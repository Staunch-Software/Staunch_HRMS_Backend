"""HR reports, statutory files (PF ECR, ESI, TDS 24Q data), the Payroll
Summary page data and the employee data check. HR only (router.py). Every
download is written to the activity history."""
from dataclasses import asdict
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session, joinedload

from app.core.db import get_db
from app.core.security import get_current_user
from app.models.org import Department, WorkLocation
from app.models.pay_group import PayGroup
from app.models.payroll_run import PayrollRun
from app.models.user import AdminUser
from app.services import audit
from app.services.payroll_engine.statutory.tds import financial_year_for
from app.services.reports.attendance import attendance_workbook
from app.services.reports.bank_recon import reconcile, reconciliation_workbook
from app.services.reports.common import (
    FINAL_STATUSES, PROVISIONAL_STATUSES, Filters, ReportError, run_label,
)
from app.services.reports.data_check import data_check
from app.services.reports.esi import build_esi, esi_workbook
from app.services.reports.leave import leave_workbook
from app.services.reports.payroll import payroll_summary, payroll_workbook
from app.services.reports.pf_ecr import build_ecr
from app.services.reports.tds_24q import build_24q, tds_workbook

router = APIRouter(tags=["reports"], dependencies=[Depends(get_current_user)])

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _fail(exc: ReportError):
    status = 404 if "not found" in str(exc).lower() else 422
    raise HTTPException(status_code=status, detail=str(exc))


def _filters(pay_group_id, department_id, work_location_id) -> Filters:
    return Filters(pay_group_id=pay_group_id, department_id=department_id, work_location_id=work_location_id)


def _file(content: bytes, filename: str, media_type: str = XLSX) -> Response:
    return Response(content=content, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


def _record(db: Session, user, key: str, summary: str, entity_id=None, **details) -> None:
    audit.record(db, user, f"report.download_{key}", entity_type="report", entity_id=entity_id,
                 summary=summary, details={k: v for k, v in details.items() if v is not None} or None)
    db.commit()


def _counts(problems: list[dict]) -> dict:
    return {"error_count": sum(1 for p in problems if p["severity"] == "error"),
            "warning_count": sum(1 for p in problems if p["severity"] != "error")}


@router.get("/reports/options")
def report_options(db: Session = Depends(get_db)):
    """Pickers for the Reports and Payroll Summary pages."""
    runs = (db.query(PayrollRun).options(joinedload(PayrollRun.pay_group))
            .filter(PayrollRun.status.in_(FINAL_STATUSES + PROVISIONAL_STATUSES))
            .order_by(PayrollRun.period_end.desc(), PayrollRun.id.desc()).all())
    months = sorted({r.period_end.strftime("%Y-%m") for r in runs}, reverse=True)
    years = sorted({financial_year_for(r.period_end) for r in runs}, reverse=True)
    return {
        "months": months,
        "financial_years": years,
        "runs": [{"id": r.id, "label": run_label(r), "status": r.status, "period_end": r.period_end.isoformat(),
                  "pay_date": r.pay_date.isoformat()} for r in runs[:100]],
        "pay_groups": [{"id": g.id, "name": g.name} for g in db.query(PayGroup).order_by(PayGroup.name)],
        "departments": [{"id": d.id, "name": d.name} for d in db.query(Department).order_by(Department.name)],
        "work_locations": [{"id": w.id, "name": w.name} for w in db.query(WorkLocation).order_by(WorkLocation.name)],
    }


@router.get("/reports/attendance-lop.xlsx")
def attendance_report(
    month: str, pay_group_id: Optional[int] = None, department_id: Optional[int] = None,
    work_location_id: Optional[int] = None, db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user),
):
    try:
        content, count = attendance_workbook(db, month, _filters(pay_group_id, department_id, work_location_id))
    except ReportError as exc:
        _fail(exc)
    _record(db, user, "attendance_lop", f"Downloaded attendance & LOP report for {month} ({count} employees)",
            month, month=month, pay_group_id=pay_group_id, department_id=department_id)
    return _file(content, f"Attendance_LOP_{month}.xlsx")


@router.get("/reports/leave-register.xlsx")
def leave_report(
    date_from: date, date_to: date, department_id: Optional[int] = None, work_location_id: Optional[int] = None,
    db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user),
):
    try:
        content, count = leave_workbook(db, date_from, date_to, _filters(None, department_id, work_location_id))
    except ReportError as exc:
        _fail(exc)
    _record(db, user, "leave_register", f"Downloaded leave register {date_from} to {date_to} ({count} applications)",
            f"{date_from}..{date_to}", department_id=department_id)
    return _file(content, f"Leave_Register_{date_from}_{date_to}.xlsx")


@router.get("/reports/payroll-summary")
def payroll_summary_data(
    month: str, pay_group_id: Optional[int] = None, department_id: Optional[int] = None,
    work_location_id: Optional[int] = None, db: Session = Depends(get_db),
):
    try:
        return payroll_summary(db, month, _filters(pay_group_id, department_id, work_location_id))
    except ReportError as exc:
        _fail(exc)


@router.get("/reports/payroll-summary.xlsx")
def payroll_summary_report(
    month: Optional[str] = None, run_id: Optional[int] = None, pay_group_id: Optional[int] = None,
    department_id: Optional[int] = None, work_location_id: Optional[int] = None,
    db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user),
):
    try:
        content, slug, count = payroll_workbook(db, month=month, run_id=run_id,
                                                filters=_filters(pay_group_id, department_id, work_location_id))
    except ReportError as exc:
        _fail(exc)
    _record(db, user, "payroll_summary", f"Downloaded payroll summary {slug} ({count} employees)", slug,
            month=month, run_id=run_id, pay_group_id=pay_group_id, department_id=department_id)
    return _file(content, f"Payroll_Summary_{slug}.xlsx")


@router.get("/reports/bank-reconciliation")
def bank_reconciliation(run_id: int, batch_id: Optional[int] = None, db: Session = Depends(get_db)):
    try:
        return reconcile(db, run_id, batch_id)
    except ReportError as exc:
        _fail(exc)


@router.get("/reports/bank-reconciliation.xlsx")
def bank_reconciliation_report(
    run_id: int, batch_id: Optional[int] = None, db: Session = Depends(get_db),
    user: AdminUser = Depends(get_current_user),
):
    try:
        data = reconcile(db, run_id, batch_id)
    except ReportError as exc:
        _fail(exc)
    _record(db, user, "bank_reconciliation",
            f"Downloaded bank reconciliation for run #{run_id} ({len(data['issues'])} issues)", run_id,
            batch_id=data["batch"]["id"] if data["batch"] else None)
    return _file(reconciliation_workbook(data), f"Bank_Reconciliation_Run_{run_id}.xlsx")


@router.get("/reports/pf-ecr/check")
def pf_ecr_check(
    month: str, pay_group_id: Optional[int] = None, department_id: Optional[int] = None,
    work_location_id: Optional[int] = None, db: Session = Depends(get_db),
):
    try:
        result = build_ecr(db, month, _filters(pay_group_id, department_id, work_location_id))
    except ReportError as exc:
        _fail(exc)
    return {"month": month, "members": len(result.members), "totals": result.totals(), "warnings": result.warnings,
            "problems": result.problems, **_counts(result.problems),
            "rows": [asdict(m) for m in result.members]}


@router.get("/reports/pf-ecr.txt")
def pf_ecr_file(
    month: str, pay_group_id: Optional[int] = None, department_id: Optional[int] = None,
    work_location_id: Optional[int] = None, db: Session = Depends(get_db),
    user: AdminUser = Depends(get_current_user),
):
    try:
        result = build_ecr(db, month, _filters(pay_group_id, department_id, work_location_id))
    except ReportError as exc:
        _fail(exc)
    _record(db, user, "pf_ecr", f"Downloaded PF ECR for {month} ({len(result.members)} members)", month,
            members=len(result.members), problems=len(result.problems), pay_group_id=pay_group_id)
    return _file(result.text.encode("utf-8"), f"PF_ECR_{month}.txt", "text/plain; charset=utf-8")


@router.get("/reports/esi/check")
def esi_check(
    month: str, pay_group_id: Optional[int] = None, department_id: Optional[int] = None,
    work_location_id: Optional[int] = None, db: Session = Depends(get_db),
):
    try:
        result = build_esi(db, month, _filters(pay_group_id, department_id, work_location_id))
    except ReportError as exc:
        _fail(exc)
    return {"month": month, "members": len(result.rows), "totals": result.totals(), "ceiling": result.ceiling,
            "warnings": result.warnings, "problems": result.problems, **_counts(result.problems),
            "rows": [asdict(r) for r in result.rows]}


@router.get("/reports/esi.xlsx")
def esi_file(
    month: str, pay_group_id: Optional[int] = None, department_id: Optional[int] = None,
    work_location_id: Optional[int] = None, db: Session = Depends(get_db),
    user: AdminUser = Depends(get_current_user),
):
    try:
        result = build_esi(db, month, _filters(pay_group_id, department_id, work_location_id))
    except ReportError as exc:
        _fail(exc)
    _record(db, user, "esi", f"Downloaded ESI contribution file for {month} ({len(result.rows)} IPs)", month,
            members=len(result.rows), problems=len(result.problems), pay_group_id=pay_group_id,
            work_location_id=work_location_id)
    return _file(esi_workbook(result), f"ESI_Contribution_{month}.xlsx")


def _quarter(value: int) -> int:
    if value not in (1, 2, 3, 4):
        raise HTTPException(status_code=422, detail="quarter must be 1, 2, 3 or 4")
    return value


@router.get("/reports/tds-24q/check")
def tds_check(
    financial_year: str, quarter: int = Query(...), pay_group_id: Optional[int] = None,
    department_id: Optional[int] = None, db: Session = Depends(get_db),
):
    try:
        result = build_24q(db, financial_year, _quarter(quarter), _filters(pay_group_id, department_id, None))
    except ReportError as exc:
        _fail(exc)
    return {"financial_year": financial_year, "quarter": quarter, "totals": result.totals(),
            "summary": result.summary, "annexure_rows": len(result.annexure), "warnings": result.warnings,
            "problems": result.problems, **_counts(result.problems)}


@router.get("/reports/tds-24q.xlsx")
def tds_file(
    financial_year: str, quarter: int = Query(...), pay_group_id: Optional[int] = None,
    department_id: Optional[int] = None, db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user),
):
    try:
        result = build_24q(db, financial_year, _quarter(quarter), _filters(pay_group_id, department_id, None))
    except ReportError as exc:
        _fail(exc)
    _record(db, user, "tds_24q",
            f"Downloaded TDS 24Q data FY {financial_year} Q{quarter} ({len(result.deductees)} deductee rows, "
            "contains full PAN)", f"{financial_year}-Q{quarter}", rows=len(result.deductees),
            annexure_rows=len(result.annexure), contains_full_pan=True)
    return _file(tds_workbook(result), f"TDS_24Q_FY{financial_year}_Q{quarter}.xlsx")


@router.get("/employees/data-check")
def employee_data_check(db: Session = Depends(get_db)):
    return data_check(db)
