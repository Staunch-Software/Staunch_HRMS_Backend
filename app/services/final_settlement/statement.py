"""Settlement read model, and the statement as PDF (payslip stack: Jinja +
xhtml2pdf, company header and logo from Payslip Settings) and Excel."""
import io
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

from app.models.final_settlement import FinalSettlement
from app.services.approval_settings import maker_checker_enabled
from app.services.final_settlement.calculate import (
    DEDUCTION,
    EARNING,
    d,
    employee_name,
    fmt_date,
    service_parts,
    service_label,
)
from app.services.payroll_settings import payslip_settings
from app.services.payslip.render import html_to_pdf, logo_data_uri, safe_filename
from app.services.payslip.words import indian_amount, rupees_in_words

HERE = Path(__file__).resolve().parent
_env = Environment(loader=FileSystemLoader(str(HERE / "templates")), autoescape=select_autoescape(["html"]))


def _f(value):
    return float(value) if value is not None else None


def employee_block(settlement: FinalSettlement) -> dict:
    e = settlement.employee
    basis = settlement.basis or {}
    return {
        "code": e.employee_code if e else None, "name": employee_name(e),
        "department": e.department.name if e and e.department else None,
        "designation": e.designation.name if e and e.designation else None,
        "location": e.work_location.name if e and e.work_location else None,
        "date_of_joining": e.date_of_joining if e else None,
        "pay_group_code": basis.get("pay_group_code"), "status": e.status if e else None,
    }


def service_of(settlement: FinalSettlement) -> dict:
    e = settlement.employee
    if e is None or e.date_of_joining is None:
        return {"years": 0, "months": 0, "days": 0, "label": ""}
    years, months, days = service_parts(e.date_of_joining, settlement.last_working_day)
    return {"years": years, "months": months, "days": days, "label": service_label(years, months, days)}


def to_dict(db: Session, s: FinalSettlement) -> dict:
    basis = s.basis or {}
    return {
        "id": s.id, "employee_id": s.employee_id, "employee": employee_block(s),
        "resignation_date": s.resignation_date, "last_working_day": s.last_working_day,
        "notice_period_days": s.notice_period_days, "notice_served_days": s.notice_served_days,
        "notice_shortfall_days": basis.get("notice_shortfall_days", max(s.notice_period_days - s.notice_served_days, 0)),
        "notice_recovery_waived": s.notice_recovery_waived, "waiver_reason": s.waiver_reason,
        "lop_days": _f(s.lop_days) if basis.get("lop_source") != "ATTENDANCE" else (basis.get("final_month") or {}).get("lop_days"),
        "lop_source": basis.get("lop_source"),
        "monthly_basic_da_override": _f(s.monthly_basic_da_override),
        "monthly_gross_override": _f(s.monthly_gross_override), "remarks": s.remarks,
        "service": service_of(s), "lines": list(s.lines or []),
        "total_earnings": _f(s.total_earnings), "total_deductions": _f(s.total_deductions),
        "net_payable": _f(s.net_payable), "net_in_words": rupees_in_words(s.net_payable),
        "warnings": list(s.warnings or []), "basis": basis, "status": s.status,
        "maker_checker": maker_checker_enabled(db),
        "calculated_by": s.calculated_by, "calculated_at": s.calculated_at, "submitted_by": s.submitted_by,
        "submitted_at": s.submitted_at, "approved_by": s.approved_by, "approved_at": s.approved_at,
        "paid_on": s.paid_on, "payment_reference": s.payment_reference, "cancelled_by": s.cancelled_by,
        "cancelled_at": s.cancelled_at, "cancel_reason": s.cancel_reason, "created_by": s.created_by,
        "created_at": s.created_at,
    }


def preview_dict(db: Session, employee, inp, result: dict) -> dict:
    """The same shape as to_dict for an unsaved calculation."""
    s = FinalSettlement(
        employee_id=employee.id, resignation_date=inp.resignation_date, last_working_day=inp.last_working_day,
        notice_period_days=result["notice_period_days"], notice_served_days=result["notice_served_days"],
        notice_recovery_waived=inp.notice_recovery_waived, waiver_reason=inp.waiver_reason, lop_days=inp.lop_days,
        monthly_basic_da_override=inp.monthly_basic_da_override, monthly_gross_override=inp.monthly_gross_override,
        remarks=inp.remarks, lines=result["lines"], warnings=result["warnings"],
        basis={**result["basis"], "service_label": result["service"]["label"]},
        total_earnings=result["total_earnings"], total_deductions=result["total_deductions"],
        net_payable=result["net_payable"], status=None,
    )
    s.employee = employee
    out = to_dict(db, s)
    if out["employee"] is not None:
        out["employee"]["status"] = employee.status
    db.expunge(s) if s in db else None
    return out


def _money(value) -> str:
    return indian_amount(value)


def statement_context(db: Session, s: FinalSettlement) -> dict:
    settings = payslip_settings(db)
    address = [ln.strip() for ln in (settings.company_address or "").splitlines() if ln.strip()]
    lines = list(s.lines or [])
    earnings = [ln for ln in lines if ln["type"] == EARNING and d(ln["amount"]) != 0]
    deductions = [ln for ln in lines if ln["type"] == DEDUCTION and d(ln["amount"]) != 0]
    notes = [ln for ln in lines if d(ln["amount"]) == 0]
    net = d(s.net_payable)
    emp = employee_block(s)
    return {
        "company": {"name": settings.company_name, "address": address, "cin": settings.company_cin,
                    "gstin": settings.company_gstin, "logo": logo_data_uri(settings)},
        "s": s, "emp": emp, "service": service_of(s)["label"],
        "doj": fmt_date(emp["date_of_joining"]), "resignation": fmt_date(s.resignation_date),
        "lwd": fmt_date(s.last_working_day), "paid_on": fmt_date(s.paid_on),
        "earnings": [{**ln, "amount_text": _money(ln["amount"])} for ln in earnings],
        "deductions": [{**ln, "amount_text": _money(ln["amount"])} for ln in deductions],
        "notes": notes, "total_earnings": _money(s.total_earnings), "total_deductions": _money(s.total_deductions),
        "net": _money(abs(net)), "net_label": "Net payable to employee" if net >= 0 else "Net recoverable from employee",
        "net_words": rupees_in_words(abs(net)), "remarks": s.remarks,
    }


def render_pdf(db: Session, s: FinalSettlement) -> bytes:
    html = _env.get_template("statement.html").render(**statement_context(db, s))
    return html_to_pdf(html)


def filename(s: FinalSettlement, ext: str) -> str:
    code = s.employee.employee_code if s.employee else s.employee_id
    return safe_filename(f"Final_Settlement_{code}_{s.last_working_day:%Y-%m-%d}") + f".{ext}"


def render_xlsx(db: Session, s: FinalSettlement) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    ctx = statement_context(db, s)
    wb = Workbook()
    ws = wb.active
    ws.title = "Final settlement"
    bold = Font(bold=True)
    ws.append([ctx["company"]["name"]])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append(["Full and final settlement statement"])
    ws.append([])
    emp = ctx["emp"]
    for label, value in (
        ("Employee", f"{emp['name']} ({emp['code']})"), ("Department", emp["department"]),
        ("Designation", emp["designation"]), ("Date of joining", ctx["doj"]), ("Resignation date", ctx["resignation"]),
        ("Last working day", ctx["lwd"]), ("Service", ctx["service"]),
        ("Notice period (days)", s.notice_period_days), ("Notice served (days)", s.notice_served_days),
        ("Status", s.status), ("Settlement #", s.id),
    ):
        ws.append([label, value])
        ws.cell(row=ws.max_row, column=1).font = bold
    ws.append([])
    ws.append(["Type", "Component", "Basis", "Amount"])
    for cell in ws[ws.max_row]:
        cell.font = bold
    for ln in s.lines or []:
        ws.append([ln["type"].title(), ln["label"], ln.get("basis") or "", float(d(ln["amount"]))])
        ws.cell(row=ws.max_row, column=4).number_format = "#,##0.00"
    ws.append([])
    for label, value in (("Total earnings", s.total_earnings), ("Total deductions", s.total_deductions),
                         ("Net payable (negative = recoverable)", s.net_payable)):
        ws.append(["", label, "", float(d(value))])
        ws.cell(row=ws.max_row, column=2).font = bold
        ws.cell(row=ws.max_row, column=4).number_format = "#,##0.00"
    ws.append(["", ctx["net_words"]])
    for col, width in (("A", 22), ("B", 40), ("C", 80), ("D", 16)):
        ws.column_dimensions[col].width = width
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
