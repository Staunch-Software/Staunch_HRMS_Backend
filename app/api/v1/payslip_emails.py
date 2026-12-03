"""HR: email a released run's payslips (password-protected PDF attached),
to every Included employee or to a chosen few. Only queues; the outbox job
sends."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import require_hr
from app.models.payroll_run import PayrollRun
from app.models.user import AdminUser
from app.schemas.email import PayslipEmailRequest, PayslipEmailResult, PayslipEmailSummary
from app.services import audit
from app.services.email import payslips as payslip_emails

router = APIRouter(tags=["payslips"])


def _run(db: Session, run_id: int) -> PayrollRun:
    run = db.get(PayrollRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Payroll run not found")
    return run


@router.get("/payroll-runs/{run_id}/payslips/email-summary", response_model=PayslipEmailSummary)
def payslip_email_summary(run_id: int, db: Session = Depends(get_db)):
    return payslip_emails.summary(db, _run(db, run_id))


@router.post("/payroll-runs/{run_id}/payslips/email", response_model=PayslipEmailResult)
def email_payslips(run_id: int, payload: Optional[PayslipEmailRequest] = None, db: Session = Depends(get_db),
                   user: AdminUser = Depends(require_hr)):
    run = _run(db, run_id)
    employee_ids = payload.employee_ids if payload else None
    try:
        result = payslip_emails.queue_payslip_emails(db, run, employee_ids, actor_id=user.id)
    except payslip_emails.PayslipEmailError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    scope = "all employees" if employee_ids is None else f"{len(employee_ids)} selected employee(s)"
    audit.record(db, user, "payslip.email", entity_type="payroll_run", entity_id=run.id,
                 summary=f"Queued {result['queued']} payslip email(s) for run #{run.id} "
                         f"({run.period_end:%b %Y}, {scope}); {len(result['without_email'])} without an email address",
                 details={"queued": result["queued"], "skipped": result["skipped"],
                          "without_email": [p["employee_code"] for p in result["without_email"]]})
    db.commit()
    return result
