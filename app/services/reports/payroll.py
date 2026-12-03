"""Payroll summary: the Payroll Summary page figures (month totals by pay group
and department against the previous month) and the per-employee Excel with
every earning, deduction and employer-cost component as a column."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.models.payroll_run import PayrollRun
from app.services.reports.common import (
    ZERO, Col, EmployeePay, Filters, ReportError, RunSelection, StatutoryCodes, collect_pay, component_names, dec,
    full_name, money, month_label, new_workbook, parse_month, previous_month, run_label, runs_for_month,
    statutory_codes, workbook_bytes, write_table,
)

FIGURES = ("gross", "deductions", "net", "employer_cost", "tds", "pf_employee", "pf_employer", "esi_employee",
           "esi_employer", "pt")
TYPE_ORDER = ("Earning", "Reimbursement", "Deduction", "EmployerCost")


def _line_figures(line, codes: StatutoryCodes) -> dict[str, Decimal]:
    entries = line.computation_breakdown or []

    def total(code_set, ctype):
        return sum((dec(e.get("resolved_amount")) for e in entries
                    if e.get("component_type") == ctype and (e.get("component_code") or "").upper() in code_set), ZERO)

    return {
        "gross": dec(line.gross_earnings), "deductions": dec(line.total_deductions), "net": dec(line.net_pay),
        "employer_cost": sum((dec(e.get("resolved_amount")) for e in entries
                              if e.get("component_type") == "EmployerCost"), ZERO),
        "tds": total(codes.tds, "Deduction"), "pf_employee": total(codes.pf_ee, "Deduction"),
        "pf_employer": total(codes.pf_er, "EmployerCost"), "esi_employee": total(codes.esi_ee, "Deduction"),
        "esi_employer": total(codes.esi_er, "EmployerCost"), "pt": total(codes.pt, "Deduction"),
    }


def _empty() -> dict:
    return {"employees": set(), **{k: ZERO for k in FIGURES}}


def _finish(bucket: dict) -> dict:
    out = {"headcount": len(bucket["employees"]), **{k: money(bucket[k]) for k in FIGURES}}
    out["pf"] = money(dec(out["pf_employee"]) + dec(out["pf_employer"]))
    out["esi"] = money(dec(out["esi_employee"]) + dec(out["esi_employer"]))
    out["total_cost"] = money(dec(out["gross"]) + dec(out["employer_cost"]))
    return out


def _aggregate(pays: list[EmployeePay], codes: StatutoryCodes) -> tuple[dict, dict, dict]:
    totals = _empty()
    groups: dict[str, dict] = defaultdict(_empty)
    departments: dict[str, dict] = defaultdict(_empty)
    for pay in pays:
        department = pay.employee.department.name if pay.employee.department else "Unassigned"
        for run, line in zip(pay.runs, pay.lines):
            figures = _line_figures(line, codes)
            group = run.pay_group.name if run.pay_group is not None else "Component engine"
            for bucket in (totals, groups[group], departments[department]):
                bucket["employees"].add(pay.employee.id)
                for key, value in figures.items():
                    bucket[key] += value
    return totals, groups, departments


def _change(current, previous) -> Optional[float]:
    current, previous = dec(current), dec(previous)
    if previous == 0:
        return None
    return round(float((current - previous) / previous * 100), 1)


def _with_previous(current: dict[str, dict], previous: dict[str, dict]) -> list[dict]:
    rows = []
    for name in sorted(set(current) | set(previous)):
        now = _finish(current[name]) if name in current else _finish(_empty())
        before = _finish(previous[name]) if name in previous else None
        rows.append({"name": name, **now, "previous_net": before["net"] if before else None,
                     "previous_gross": before["gross"] if before else None,
                     "change_net_pct": _change(now["net"], before["net"]) if before else None})
    return rows


def _runs_info(selection: RunSelection) -> list[dict]:
    return [{"id": r.id, "label": run_label(r), "status": r.status, "pay_date": r.pay_date.isoformat(),
             "period_start": r.period_start.isoformat(), "period_end": r.period_end.isoformat()}
            for r in selection.runs]


def payroll_summary(db: Session, month: str, filters: Optional[Filters] = None) -> dict:
    first, last = parse_month(month)
    filters = filters or Filters()
    codes = statutory_codes(db)
    selection = runs_for_month(db, first, last, filters.pay_group_id)
    totals, groups, departments = _aggregate(collect_pay(db, selection.runs, filters), codes)

    prev_first = previous_month(first)
    prev_selection = runs_for_month(db, prev_first, first - timedelta(days=1), filters.pay_group_id)
    prev_totals, prev_groups, prev_departments = _aggregate(collect_pay(db, prev_selection.runs, filters), codes)

    current = _finish(totals)
    previous = _finish(prev_totals) if prev_selection.runs else None
    return {
        "month": month,
        "label": month_label(first),
        "runs": _runs_info(selection),
        "warnings": selection.warnings,
        "totals": current,
        "previous": {"month": prev_first.strftime("%Y-%m"), "label": month_label(prev_first), "totals": previous}
        if previous else None,
        "change_pct": {k: _change(current[k], previous[k]) for k in current} if previous else {},
        "by_pay_group": _with_previous(groups, prev_groups if previous else {}),
        "by_department": _with_previous(departments, prev_departments if previous else {}),
    }


# --- Excel ------------------------------------------------------------------

def _component_columns(pays: list[EmployeePay]) -> list[tuple[str, str, str]]:
    names = component_names(pays)
    keys = sorted(names, key=lambda k: (TYPE_ORDER.index(k[0]) if k[0] in TYPE_ORDER else 9, k[1]))
    return [(ctype, code, names[(ctype, code)]) for ctype, code in keys]


def _section_columns(components, ctype: str) -> list[Col]:
    return [Col(f"{t}:{code}", f"{name} ({code})", "money", True) for t, code, name in components if t == ctype]


def _columns(components, lead: list[Col]) -> list[Col]:
    cols = list(lead)
    cols += _section_columns(components, "Earning")
    cols.append(Col("gross", "Gross earnings", "money", True))
    cols += _section_columns(components, "Reimbursement")
    cols += _section_columns(components, "Deduction")
    cols.append(Col("deductions", "Total deductions", "money", True))
    cols.append(Col("net", "Net pay", "money", True))
    cols += _section_columns(components, "EmployerCost")
    cols.append(Col("employer_cost", "Employer cost", "money", True))
    cols.append(Col("total_cost", "Total cost (gross + employer)", "money", True))
    return cols


def _group_rows(pays: list[EmployeePay], key_of) -> list[dict]:
    groups: dict[str, dict] = {}
    for pay in pays:
        for run, line in zip(pay.runs, pay.lines):
            name = key_of(pay, run)
            row = groups.setdefault(name, {"name": name, "employees": set(), "gross": ZERO, "deductions": ZERO,
                                           "net": ZERO, "employer_cost": ZERO})
            row["employees"].add(pay.employee.id)
            row["gross"] += dec(line.gross_earnings)
            row["deductions"] += dec(line.total_deductions)
            row["net"] += dec(line.net_pay)
            for entry in line.computation_breakdown or []:
                ctype, code = entry.get("component_type"), (entry.get("component_code") or "").upper()
                if ctype in TYPE_ORDER and code and not code.startswith("_"):
                    row[f"{ctype}:{code}"] = row.get(f"{ctype}:{code}", ZERO) + dec(entry.get("resolved_amount"))
                    if ctype == "EmployerCost":
                        row["employer_cost"] += dec(entry.get("resolved_amount"))
    rows = []
    for name in sorted(groups):
        row = groups[name]
        row["headcount"] = len(row.pop("employees"))
        row["total_cost"] = row["gross"] + row["employer_cost"]
        rows.append(row)
    return rows


def payroll_workbook(db: Session, *, month: Optional[str] = None, run_id: Optional[int] = None,
                     filters: Optional[Filters] = None) -> tuple[bytes, str, int]:
    filters = filters or Filters()
    if run_id is not None:
        run = db.get(PayrollRun, run_id)
        if run is None:
            raise ReportError("Payroll run not found")
        selection = RunSelection([run], [])
        title = f"Payroll summary - {run_label(run)}, {run.period_start:%d %b %Y} to {run.period_end:%d %b %Y}"
        slug = f"run-{run.id}"
    elif month:
        first, last = parse_month(month)
        selection = runs_for_month(db, first, last, filters.pay_group_id)
        title = f"Payroll summary - {month_label(first)}"
        slug = month
    else:
        raise ReportError("Give a month or a run_id")

    pays = collect_pay(db, selection.runs, filters)
    components = _component_columns(pays)
    rows = []
    for pay in pays:
        employee = pay.employee
        row = {"employee_code": employee.employee_code, "name": full_name(employee),
               "department": employee.department.name if employee.department else "",
               "pay_group": pay.pay_group_names, "runs": ", ".join(f"#{r.id}" for r in pay.runs),
               "paid_days": float(pay.paid_days), "lop_days": float(pay.lop_days),
               "gross": pay.gross, "deductions": pay.deductions, "net": pay.net, "employer_cost": pay.employer_cost,
               "total_cost": pay.gross + pay.employer_cost}
        for (ctype, code), value in pay.components.items():
            row[f"{ctype}:{code}"] = value
        rows.append(row)

    notes = [f"Runs: {', '.join(run_label(r) + ' ' + r.status for r in selection.runs) or 'none'}"]
    notes += selection.warnings
    wb = new_workbook()
    write_table(wb, "Employees", _columns(components, [
        Col("employee_code", "Employee code"), Col("name", "Name"), Col("department", "Department"),
        Col("pay_group", "Pay group"), Col("runs", "Run"), Col("paid_days", "Paid days", "number", True),
        Col("lop_days", "LOP days", "number", True)]), rows, heading=title, notes=notes, freeze_cols=2)
    group_lead = [Col("name", "Pay group"), Col("headcount", "Employees", "int", True)]
    write_table(wb, "By pay group", _columns(components, group_lead),
                _group_rows(pays, lambda p, r: r.pay_group.name if r.pay_group is not None else "Component engine"),
                heading=title, freeze_cols=1)
    dept_lead = [Col("name", "Department"), Col("headcount", "Employees", "int", True)]
    write_table(wb, "By department", _columns(components, dept_lead),
                _group_rows(pays, lambda p, r: p.employee.department.name if p.employee.department else "Unassigned"),
                heading=title, freeze_cols=1)
    return workbook_bytes(wb), slug, len(rows)
