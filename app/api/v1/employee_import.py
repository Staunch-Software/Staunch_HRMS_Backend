"""Employee master Excel import: upload -> preview -> commit.

Preview parses the whole workbook (all expected sheets combined, de-duplicated
by normalized employee code with sheet precedence), compares it with the
database without writing anything, and stores the parsed records in the
short-lived batch store. Commit re-plans that batch against the current
database state and applies it in one transaction.
"""
from io import BytesIO

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import get_current_user
from app.models.user import AdminUser
from app.services import audit
from app.services.employee_import import service
from app.services.employee_import.export import build_master_export
from app.services.employee_import.template import build_master_template
from app.services.employee_import.workbook import read_master_workbook
from app.services.excel_import import batch_store
from app.services.excel_import.excel_reader import ExcelParseError

router = APIRouter(tags=["employee-import"], dependencies=[Depends(get_current_user)])

BATCH_MODE = "employee-master"


class MasterImportCommitRequest(BaseModel):
    batch_id: str


@router.get("/employees/import/master/template")
def master_import_template():
    return StreamingResponse(
        BytesIO(build_master_template()),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="employee_master_template.xlsx"'},
    )


@router.get("/employees/import/master/export")
def master_export(db: Session = Depends(get_db), user: AdminUser = Depends(get_current_user)):
    content, count = build_master_export(db)
    audit.record(db, user, "employee_import.export", entity_type="employee_import",
                 summary=f"Downloaded the employee master export ({count} employees, with full PAN, Aadhaar and "
                         "bank account numbers)")
    db.commit()
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="employee_master_export.xlsx"'},
    )


@router.post("/employees/import/master/preview")
async def preview_master_import(file: UploadFile = File(...), db: Session = Depends(get_db)):
    file_bytes = await file.read()
    try:
        parsed = read_master_workbook(file_bytes)
    except ExcelParseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = service.preview(db, parsed)
    batch = batch_store.create(run_id=None, mode=BATCH_MODE, raw_rows=service.records_to_batch(parsed.records))
    return {"batch_id": batch.batch_id, **result}


@router.post("/employees/import/master/commit")
def commit_master_import(payload: MasterImportCommitRequest, db: Session = Depends(get_db),
                         user: AdminUser = Depends(get_current_user)):
    batch = batch_store.get(payload.batch_id)
    if not batch or batch.mode != BATCH_MODE:
        raise HTTPException(
            status_code=404,
            detail="Import batch not found or has expired - please upload the file again.",
        )
    result = service.commit(db, service.records_from_batch(batch.raw_rows))
    counts = {k: v for k, v in result.items() if isinstance(v, int)}
    audit.record(db, user, "employee_import.commit", entity_type="employee_import", entity_id=payload.batch_id,
                 summary=(f"Imported the employee master: {counts.get('created', 0)} added, "
                          f"{counts.get('updated', 0)} updated, {counts.get('skipped', 0)} skipped"),
                 details=counts)
    db.commit()
    batch_store.delete(payload.batch_id)
    return {"batch_id": payload.batch_id, **result}
