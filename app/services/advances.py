"""Salary advances: outstanding balance, recovery schedule, and the payroll
integration (an ADVANCE_RECOVERY deduction added after the pay group's
strategy and TDS, before net rounding).

Run lifecycle: recoveries a run writes are PROVISIONAL; approving the run
makes them FINAL (and closes advances that are then fully recovered);
recalculating, cancelling or deleting the run removes them."""
from datetime import date
from decimal import ROUND_UP, Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.models.salary_advance import (
    ADVANCE_ACTIVE,
    ADVANCE_CLOSED,
    RECOVERY_FINAL,
    RECOVERY_PROVISIONAL,
    AdvanceRecovery,
    SalaryAdvance,
)

ZERO = Decimal("0")
CENT = Decimal("0.01")
RECOVERY_CODE = "ADVANCE_RECOVERY"
RECOVERY_LABEL = "Salary advance recovery"
SYSTEM = "system"
MAX_SCHEDULE_MONTHS = 120


def d(value) -> Decimal:
    if value is None:
        return ZERO
    return value if isinstance(value, Decimal) else Decimal(str(value))


def month_of(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def add_months(month: str, n: int) -> str:
    year, mon = (int(x) for x in month.split("-"))
    index = year * 12 + (mon - 1) + n
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def valid_month(value: Optional[str]) -> bool:
    if not value or len(value) != 7 or value[4] != "-":
        return False
    try:
        year, mon = int(value[:4]), int(value[5:])
    except ValueError:
        return False
    return 1900 < year < 3000 and 1 <= mon <= 12


def installment_for(amount, installments: int) -> Decimal:
    return (d(amount) / Decimal(installments)).quantize(CENT, rounding=ROUND_UP)


def recovered(advance: SalaryAdvance, final_only: bool = False) -> Decimal:
    return sum(
        (d(r.amount) for r in advance.recoveries if not final_only or r.status == RECOVERY_FINAL), ZERO
    )


def outstanding(advance: SalaryAdvance) -> Decimal:
    return max(d(advance.amount) - recovered(advance), ZERO)


def _recovered_months(advance: SalaryAdvance) -> set[str]:
    return {r.month for r in advance.recoveries}


def schedule(advance: SalaryAdvance) -> list[dict]:
    """Projected recoveries from the first month without a recovery."""
    if advance.status != ADVANCE_ACTIVE:
        return []
    left = outstanding(advance)
    done = _recovered_months(advance)
    month = advance.recovery_start
    if done:
        month = max(month, add_months(max(done), 1))
    skips = set(advance.skip_months or [])
    installment = d(advance.installment_amount)
    rows = []
    for _ in range(MAX_SCHEDULE_MONTHS):
        if left <= 0 or installment <= 0:
            break
        if month in skips:
            rows.append({"month": month, "amount": 0.0, "skipped": True})
        else:
            amount = min(installment, left)
            rows.append({"month": month, "amount": float(amount), "skipped": False})
            left -= amount
        month = add_months(month, 1)
    return rows


def next_recovery_month(advance: SalaryAdvance) -> Optional[str]:
    return next((row["month"] for row in schedule(advance) if not row["skipped"]), None)


def close_if_recovered(advance: SalaryAdvance, on: date) -> bool:
    if advance.status == ADVANCE_ACTIVE and recovered(advance, final_only=True) >= d(advance.amount):
        advance.status = ADVANCE_CLOSED
        advance.closed_on = on
        advance.closed_by = SYSTEM
        advance.close_note = "Fully recovered"
        return True
    return False


def _reopen_if_short(advance: SalaryAdvance) -> None:
    if advance.status == ADVANCE_CLOSED and advance.closed_by == SYSTEM and outstanding(advance) > 0:
        advance.status = ADVANCE_ACTIVE
        advance.closed_on = None
        advance.closed_by = None
        advance.close_note = None


# --- payroll run integration -----------------------------------------------

def clear_run_recoveries(db: Session, run_id: int) -> int:
    """Removes every recovery the run wrote (recalculate / cancel / delete)
    and reopens advances that had closed on them."""
    rows = db.query(AdvanceRecovery).filter(AdvanceRecovery.payroll_run_id == run_id).all()
    advances = {r.advance for r in rows}
    for row in rows:
        row.advance.recoveries.remove(row)
        db.delete(row)
    db.flush()
    for advance in advances:
        _reopen_if_short(advance)
    return len(rows)


def finalize_run_recoveries(db: Session, run) -> int:
    rows = db.query(AdvanceRecovery).filter(
        AdvanceRecovery.payroll_run_id == run.id, AdvanceRecovery.status == RECOVERY_PROVISIONAL
    ).all()
    for row in rows:
        row.status = RECOVERY_FINAL
    db.flush()
    for advance in {r.advance for r in rows}:
        close_if_recovered(advance, run.period_end)
    return len(rows)


def due_advances(db: Session, employee_id: int, month: str) -> list[SalaryAdvance]:
    advances = (
        db.query(SalaryAdvance)
        .filter(SalaryAdvance.employee_id == employee_id, SalaryAdvance.status == ADVANCE_ACTIVE,
                SalaryAdvance.recovery_start <= month)
        .order_by(SalaryAdvance.given_on, SalaryAdvance.id)
        .all()
    )
    return [a for a in advances if month not in (a.skip_months or []) and month not in _recovered_months(a)
            and outstanding(a) > 0]


def apply_to_result(db: Session, run, employee, result, net_rounding: str) -> None:
    """Adds this month's recovery for the employee's active advances as one
    ADVANCE_RECOVERY deduction (never more than the net pay left) and writes
    a PROVISIONAL recovery per advance."""
    month = month_of(run.period_end)
    advances = due_advances(db, employee.id, month)
    if not advances:
        return
    from app.services.payroll_engine.pay_groups.base import EARNING, DEDUCTION, ZERO as PZ, _is_round_off

    available = sum((ln.amount for ln in result.lines if ln.kind == EARNING and not _is_round_off(ln)), PZ) - sum(
        (ln.amount for ln in result.lines if ln.kind == DEDUCTION), PZ)
    available = max(available.quantize(CENT), ZERO)
    total = ZERO
    parts = []
    for advance in advances:
        due = min(d(advance.installment_amount), outstanding(advance))
        amount = min(due, available - total)
        if amount <= 0:
            result.warnings.append(
                f"Salary advance #{advance.id}: no recovery this month, the net pay is fully used.")
            continue
        if amount < due:
            result.warnings.append(
                f"Salary advance #{advance.id}: recovered {amount} of the {due} installment (net pay limit).")
        recovery = AdvanceRecovery(payroll_run_id=run.id, amount=amount, month=month, status=RECOVERY_PROVISIONAL)
        advance.recoveries.append(recovery)
        db.add(recovery)
        total += amount
        parts.append(f"advance #{advance.id}: {amount} of {d(advance.amount)} (balance after {outstanding(advance)})")
    if total > 0:
        result.add_deduction(RECOVERY_CODE, RECOVERY_LABEL, total, "; ".join(parts), net_rounding)


# --- serialisation -----------------------------------------------------------

def _name(employee) -> str:
    if employee is None:
        return ""
    return " ".join(p for p in (employee.first_name, employee.middle_name, employee.last_name) if p)


def recovery_dict(r: AdvanceRecovery) -> dict:
    return {
        "id": r.id, "month": r.month, "amount": float(d(r.amount)), "status": r.status,
        "payroll_run_id": r.payroll_run_id, "settlement_id": r.settlement_id, "note": r.note,
        "created_at": r.created_at,
    }


def advance_dict(advance: SalaryAdvance, detail: bool = False) -> dict:
    employee = advance.employee
    out = {
        "id": advance.id, "employee_id": advance.employee_id,
        "employee_code": employee.employee_code if employee else None, "employee_name": _name(employee),
        "amount": float(d(advance.amount)), "given_on": advance.given_on, "reason": advance.reason,
        "recovery_start": advance.recovery_start, "installment_amount": float(d(advance.installment_amount)),
        "installments": advance.installments, "status": advance.status, "notes": advance.notes,
        "skip_months": list(advance.skip_months or []), "recovered": float(recovered(advance)),
        "recovered_final": float(recovered(advance, final_only=True)), "outstanding": float(outstanding(advance)),
        "next_recovery_month": next_recovery_month(advance), "created_by": advance.created_by,
        "created_at": advance.created_at, "closed_on": advance.closed_on, "close_note": advance.close_note,
    }
    if detail:
        out["recoveries"] = [recovery_dict(r) for r in advance.recoveries]
        out["schedule"] = schedule(advance)
    return out
