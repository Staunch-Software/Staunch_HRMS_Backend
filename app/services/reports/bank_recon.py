"""Bank transfer reconciliation for a payroll run: net pay of every Included
line against the latest generated bank file. Account numbers are compared
by keyed hash and only ever output masked."""
from collections import defaultdict
from typing import Optional

from sqlalchemy.orm import Session, joinedload

from app.core.crypto import hmac_hash, mask_tail
from app.models.disbursement import DisbursementBatch, DisbursementBatchItem
from app.models.employee import EmployeeBankAccount
from app.models.payroll_run import PayrollRun, PayrollRunLineItem
from app.services.reports.common import (
    ACCOUNT_RE, IFSC_RE, Col, ReportError, dec, full_name, money, new_workbook, run_label, workbook_bytes,
    write_table,
)

ISSUE_LABELS = {
    "missing_from_file": "Missing from bank file",
    "amount_mismatch": "Amount differs from net pay",
    "not_payable": "In file but not payable in the run",
    "duplicate_account": "Account used by more than one employee",
    "no_bank_details": "No bank details",
    "invalid_bank_details": "Invalid account number or IFSC",
    "bank_changed": "Bank account changed after the file was generated",
}
ERROR_ISSUES = {"missing_from_file", "amount_mismatch", "not_payable", "duplicate_account", "no_bank_details",
                "invalid_bank_details"}


def _active_accounts(db: Session, employee_ids) -> dict[int, EmployeeBankAccount]:
    accounts = {}
    for account in (db.query(EmployeeBankAccount)
                    .filter(EmployeeBankAccount.employee_id.in_(list(employee_ids)),
                            EmployeeBankAccount.is_active.is_(True))
                    .order_by(EmployeeBankAccount.is_primary.asc(), EmployeeBankAccount.id.asc())):
        accounts[account.employee_id] = account
    return accounts


def reconcile(db: Session, run_id: int, batch_id: Optional[int] = None) -> dict:
    run = db.query(PayrollRun).options(joinedload(PayrollRun.pay_group)).filter(PayrollRun.id == run_id).first()
    if run is None:
        raise ReportError("Payroll run not found")
    batches = db.query(DisbursementBatch).filter(DisbursementBatch.payroll_run_id == run.id)
    if batch_id is not None:
        batch = batches.filter(DisbursementBatch.id == batch_id).first()
        if batch is None:
            raise ReportError("Bank file not found for this run")
    else:
        batch = batches.order_by(DisbursementBatch.generated_at.desc(), DisbursementBatch.id.desc()).first()

    lines = (db.query(PayrollRunLineItem).options(joinedload(PayrollRunLineItem.employee))
             .filter(PayrollRunLineItem.payroll_run_id == run.id).order_by(PayrollRunLineItem.id).all())
    lines_by_id = {line.id: line for line in lines}
    payable = [line for line in lines if line.status == "Included" and dec(line.net_pay) > 0]
    items = (db.query(DisbursementBatchItem).filter(DisbursementBatchItem.disbursement_batch_id == batch.id)
             .order_by(DisbursementBatchItem.id).all()) if batch else []
    items_by_line = defaultdict(list)
    for item in items:
        items_by_line[item.payroll_run_line_item_id].append(item)
    accounts = _active_accounts(db, {line.employee_id for line in lines})

    issues: list[dict] = []
    rows: list[dict] = []

    def add_issue(code, line=None, item=None, detail="", account_masked=None):
        employee = line.employee if line is not None else None
        issues.append({
            "issue": code, "label": ISSUE_LABELS[code], "severity": "error" if code in ERROR_ISSUES else "warning",
            "employee_id": employee.id if employee else None,
            "employee_code": employee.employee_code if employee else (item.employee_code if item else ""),
            "name": full_name(employee) if employee else (item.beneficiary_name if item else ""),
            "net_pay": money(line.net_pay) if line is not None else None,
            "file_amount": money(item.amount) if item is not None else None,
            "account": account_masked, "detail": detail,
        })

    hash_owners: dict[str, set] = defaultdict(set)
    item_hash = {}
    for item in items:
        digest = hmac_hash(item.account_number)
        item_hash[item.id] = digest
        line = lines_by_id.get(item.payroll_run_line_item_id)
        hash_owners[digest].add(line.employee_id if line else item.employee_code)

    for line in payable:
        employee = line.employee
        account = accounts.get(line.employee_id)
        current_masked = mask_tail(account.account_number) if account else None
        if account is None:
            add_issue("no_bank_details", line, detail="No active bank account on the employee record.")
        elif not ACCOUNT_RE.match((account.account_number or "").strip()) or not IFSC_RE.match(
                (account.ifsc_code or "").strip().upper()):
            add_issue("invalid_bank_details", line, account_masked=current_masked,
                      detail="Account number must be 9-18 digits and IFSC like ABCD0123456.")
        file_items = items_by_line.get(line.id, [])
        file_total = sum((dec(i.amount) for i in file_items), dec(0))
        masked = mask_tail(file_items[0].account_number) if file_items else current_masked
        status = "Matched"
        if batch is not None and not file_items:
            status = "Missing"
            add_issue("missing_from_file", line, account_masked=current_masked)
        elif file_items and file_total != dec(line.net_pay):
            status = "Mismatch"
            add_issue("amount_mismatch", line, file_items[0], account_masked=masked,
                      detail=f"Difference {money(file_total - dec(line.net_pay)):,.2f}")
        if file_items and account is not None and hmac_hash(account.account_number) != item_hash[file_items[0].id]:
            add_issue("bank_changed", line, file_items[0], account_masked=masked,
                      detail=f"File pays {masked}; the employee record now has {current_masked}.")
        rows.append({"employee_code": employee.employee_code, "name": full_name(employee),
                     "net_pay": money(line.net_pay), "file_amount": money(file_total) if file_items else None,
                     "difference": money(file_total - dec(line.net_pay)) if file_items else None,
                     "account": masked, "ifsc": file_items[0].ifsc_code if file_items else (
                         account.ifsc_code if account else None),
                     "status": status if batch is not None else "No bank file"})

    payable_ids = {line.id for line in payable}
    for item in items:
        if item.payroll_run_line_item_id not in payable_ids:
            line = lines_by_id.get(item.payroll_run_line_item_id)
            state = line.status if line is not None else "missing"
            add_issue("not_payable", line, item, account_masked=mask_tail(item.account_number),
                      detail=f"Run line status is {state}.")
    for item in items:
        if len(hash_owners[item_hash[item.id]]) > 1:
            line = lines_by_id.get(item.payroll_run_line_item_id)
            add_issue("duplicate_account", line, item, account_masked=mask_tail(item.account_number),
                      detail=f"{len(hash_owners[item_hash[item.id]])} employees share this account in the file.")

    run_net = sum((dec(line.net_pay) for line in payable), dec(0))
    file_total = sum((dec(item.amount) for item in items), dec(0))
    counts = defaultdict(int)
    for issue in issues:
        counts[issue["issue"]] += 1
    return {
        "run": {"id": run.id, "label": run_label(run), "status": run.status,
                "period_end": run.period_end.isoformat(), "pay_date": run.pay_date.isoformat()},
        "batch": {"id": batch.id, "file_name": batch.file_name, "version": batch.version, "status": batch.status,
                  "generated_at": batch.generated_at.isoformat() if batch.generated_at else None}
        if batch else None,
        "warnings": [] if batch else ["No bank file has been generated for this run yet."],
        "totals": {"payable_employees": len(payable), "run_net": money(run_net), "file_items": len(items),
                   "file_total": money(file_total), "difference": money(file_total - run_net)},
        "issue_counts": [{"issue": k, "label": ISSUE_LABELS[k], "count": v} for k, v in counts.items()],
        "issues": issues,
        "rows": rows,
    }


def reconciliation_workbook(data: dict) -> bytes:
    wb = new_workbook()
    run = data["run"]
    batch = data["batch"]
    heading = f"Bank transfer reconciliation - {run['label']}"
    notes = [f"Bank file: {batch['file_name']} (version {batch['version']})" if batch else
             "No bank file has been generated for this run yet.",
             f"Run net pay {data['totals']['run_net']:,.2f}; bank file total {data['totals']['file_total']:,.2f}; "
             f"difference {data['totals']['difference']:,.2f}.",
             "Account numbers are masked."]
    write_table(wb, "Issues", [
        Col("label", "Issue"), Col("employee_code", "Employee code"), Col("name", "Name"),
        Col("net_pay", "Net pay", "money"), Col("file_amount", "Bank file amount", "money"),
        Col("account", "Account (masked)"), Col("detail", "Detail"),
    ], data["issues"], heading=heading, notes=notes, totals=False, freeze_cols=1)
    write_table(wb, "All employees", [
        Col("employee_code", "Employee code"), Col("name", "Name"), Col("net_pay", "Net pay", "money", True),
        Col("file_amount", "Bank file amount", "money", True), Col("difference", "Difference", "money", True),
        Col("account", "Account (masked)"), Col("ifsc", "IFSC"), Col("status", "Status"),
    ], data["rows"], heading=heading, freeze_cols=2)
    return workbook_bytes(wb)
