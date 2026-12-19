"""HR activity history: who did what, to which record and employee, and when."""
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Font
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.models.audit import AuditLog
from app.models.employee import Employee
from app.services.reporting import employee_full_name

router = APIRouter(prefix="/audit-logs", tags=["audit-logs"])

LOCAL_TZ = timezone(timedelta(hours=5, minutes=30))
EXPORT_LIMIT = 50000

# First segment of the action -> category shown on the Activity page.
CATEGORY_PREFIXES: dict[str, tuple[str, ...]] = {
    "security": ("auth", "employee_login", "user"),
    "people": ("employee", "department", "designation", "location", "work_location", "pay_profile",
               "salary_structure", "employee_import"),
    "leave": ("leave", "leave_balance", "leave_credit", "leave_type", "permission", "wfh"),
    "attendance": ("attendance", "regularization", "missed_punch", "mobile_punch", "mobile_device",
                   "attendance_month"),
    "payroll": ("payroll_run", "bank_file", "pay_group", "salary_component", "variable_input", "payslip",
                "disbursement", "advance", "advance_salary", "salary_advance", "settlement", "final_settlement",
                "statutory", "report"),
    "recruitment": ("recruitment",),
    "settings": ("settings", "holiday", "office_location", "approval_settings", "attendance_policy",
                 "payroll_settings", "notification_settings", "email_settings"),
}
CATEGORIES = tuple(CATEGORY_PREFIXES) + ("other",)


def category_of(action: str) -> str:
    head = (action or "").split(".", 1)[0]
    for category, prefixes in CATEGORY_PREFIXES.items():
        if head in prefixes:
            return category
    return "other"


class AuditLogRead(BaseModel):
    id: int
    created_at: datetime
    actor_user_id: Optional[int] = None
    actor_username: Optional[str] = None
    action: str
    category: str
    entity_type: str
    entity_id: Optional[str] = None
    employee_id: Optional[int] = None
    employee_code: Optional[str] = None
    employee_name: Optional[str] = None
    summary: str
    details: Optional[Any] = None
    ip_address: Optional[str] = None


class AuditLogPage(BaseModel):
    items: list[AuditLogRead]
    total: int
    page: int
    page_size: int


class AuditFilterOptions(BaseModel):
    categories: list[str]
    actors: list[str]
    entity_types: list[str]


def _local_start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=LOCAL_TZ).astimezone(timezone.utc)


def _filtered(db: Session, date_from: Optional[date], date_to: Optional[date], employee_id: Optional[int],
              actor: Optional[str], category: Optional[str], action: Optional[str], entity_type: Optional[str],
              q: Optional[str]):
    query = db.query(AuditLog)
    if date_from:
        query = query.filter(AuditLog.created_at >= _local_start(date_from))
    if date_to:
        query = query.filter(AuditLog.created_at < _local_start(date_to + timedelta(days=1)))
    if employee_id:
        query = query.filter(AuditLog.employee_id == employee_id)
    if actor and actor.strip():
        query = query.filter(AuditLog.actor_username == actor.strip())
    if category:
        if category == "other":
            known = [p for prefixes in CATEGORY_PREFIXES.values() for p in prefixes]
            for head in known:
                query = query.filter(AuditLog.action != head, ~AuditLog.action.startswith(f"{head}."))
        elif category in CATEGORY_PREFIXES:
            heads = CATEGORY_PREFIXES[category]
            query = query.filter(or_(*[AuditLog.action.startswith(f"{h}.") for h in heads],
                                     AuditLog.action.in_(heads)))
    if action and action.strip():
        query = query.filter(AuditLog.action.startswith(action.strip()))
    if entity_type and entity_type.strip():
        query = query.filter(AuditLog.entity_type == entity_type.strip())
    if q and q.strip():
        query = query.filter(AuditLog.summary.ilike(f"%{q.strip()}%"))
    return query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())


def _read(rows: list[AuditLog], db: Session) -> list[AuditLogRead]:
    ids = {r.employee_id for r in rows if r.employee_id}
    employees = {e.id: e for e in db.query(Employee).filter(Employee.id.in_(ids)).all()} if ids else {}
    out = []
    for r in rows:
        employee = employees.get(r.employee_id)
        out.append(AuditLogRead(
            id=r.id, created_at=r.created_at, actor_user_id=r.actor_user_id, actor_username=r.actor_username,
            action=r.action, category=category_of(r.action), entity_type=r.entity_type, entity_id=r.entity_id,
            employee_id=r.employee_id, employee_code=employee.employee_code if employee else None,
            employee_name=employee_full_name(employee) if employee else None,
            summary=r.summary, details=r.details, ip_address=r.ip_address,
        ))
    return out


@router.get("", response_model=AuditLogPage)
def list_audit_logs(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    employee_id: Optional[int] = None,
    actor: Optional[str] = None,
    category: Optional[str] = None,
    action: Optional[str] = None,
    entity_type: Optional[str] = None,
    q: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    query = _filtered(db, date_from, date_to, employee_id, actor, category, action, entity_type, q)
    total = query.order_by(None).count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    return AuditLogPage(items=_read(rows, db), total=total, page=page, page_size=page_size)


@router.get("/filters", response_model=AuditFilterOptions)
def audit_filter_options(db: Session = Depends(get_db)):
    actors = [a for (a,) in db.query(AuditLog.actor_username).distinct().order_by(AuditLog.actor_username) if a]
    entity_types = [t for (t,) in db.query(AuditLog.entity_type).distinct().order_by(AuditLog.entity_type) if t]
    return AuditFilterOptions(categories=list(CATEGORIES), actors=actors, entity_types=entity_types)


def _details_text(details: Any) -> str:
    if not details:
        return ""
    if isinstance(details, dict):
        parts = []
        for key, value in details.items():
            if isinstance(value, dict) and set(value) <= {"from", "to"}:
                parts.append(f"{key}: {value.get('from')} -> {value.get('to')}")
            else:
                parts.append(f"{key}: {value}")
        return "; ".join(parts)
    return str(details)


@router.get("/export")
def export_audit_logs(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    employee_id: Optional[int] = None,
    actor: Optional[str] = None,
    category: Optional[str] = None,
    action: Optional[str] = None,
    entity_type: Optional[str] = None,
    q: Optional[str] = None,
    db: Session = Depends(get_db),
):
    query = _filtered(db, date_from, date_to, employee_id, actor, category, action, entity_type, q)
    items = _read(query.limit(EXPORT_LIMIT).all(), db)
    wb = Workbook()
    ws = wb.active
    ws.title = "Activity"
    headers = ["When (IST)", "User", "Category", "Action", "Employee code", "Employee", "Summary", "Details",
               "Record", "IP address"]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for item in items:
        when = item.created_at if item.created_at.tzinfo else item.created_at.replace(tzinfo=timezone.utc)
        ws.append([
            when.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"), item.actor_username or "", item.category,
            item.action, item.employee_code or "", item.employee_name or "", item.summary,
            _details_text(item.details), f"{item.entity_type} {item.entity_id or ''}".strip(), item.ip_address or "",
        ])
    for column, width in zip("ABCDEFGHIJ", (20, 16, 12, 28, 14, 24, 60, 60, 22, 16)):
        ws.column_dimensions[column].width = width
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    stamp = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M")
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="activity_history_{stamp}.xlsx"'},
    )
