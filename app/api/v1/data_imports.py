"""Go-live Excel imports (pay profiles, opening salary/TDS, opening leave
balances): template download -> upload preview -> commit.

Preview reads the file and plans every row without writing; the rows are
kept in the short-lived batch store. Commit plans them again against the
current data and applies the rows without errors in one transaction."""
from io import BytesIO
from types import ModuleType

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import get_current_user
from app.models.user import AdminUser
from app.services import audit
from app.services.data_imports import IMPORTS
from app.services.data_imports.common import ImportFileError, summary
from app.services.excel_import import batch_store

router = APIRouter(tags=["data-imports"], dependencies=[Depends(get_current_user)])
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class CommitRequest(BaseModel):
    batch_id: str


def _module(kind: str) -> ModuleType:
    module = IMPORTS.get(kind)
    if module is None:
        raise HTTPException(status_code=404, detail=f"Unknown import '{kind}'.")
    return module


@router.get("/data-imports/{kind}/template")
def import_template(kind: str, db: Session = Depends(get_db)):
    content, filename = _module(kind).build_template(db)
    return StreamingResponse(BytesIO(content), media_type=XLSX,
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/data-imports/{kind}/preview")
async def preview_import(kind: str, file: UploadFile = File(...), db: Session = Depends(get_db)):
    module = _module(kind)
    content = await file.read()
    try:
        rows = module.read(db, content)
    except ImportFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    plans = module.plan(db, rows)
    db.rollback()
    batch = batch_store.create(run_id=None, mode=f"data-import:{kind}", raw_rows=rows,
                               meta={"filename": file.filename})
    return {"batch_id": batch.batch_id, "summary": summary(plans), "rows": [p.to_response() for p in plans]}


@router.post("/data-imports/{kind}/commit")
def commit_import(kind: str, payload: CommitRequest, db: Session = Depends(get_db),
                  user: AdminUser = Depends(get_current_user)):
    module = _module(kind)
    batch = batch_store.get(payload.batch_id)
    if batch is None or batch.mode != f"data-import:{kind}":
        raise HTTPException(status_code=404, detail="Import batch not found or expired; upload the file again.")
    plans = module.plan(db, batch.raw_rows)
    result = module.apply(db, plans, user)
    counts = summary(plans)
    audit.record(db, user, f"data_import.{kind}", entity_type="data_import", entity_id=payload.batch_id,
                 summary=f"{module.TITLE} imported from {batch.meta.get('filename') or 'Excel'}: "
                         f"{result.get('saved', 0)} saved, {counts['unchanged']} unchanged, "
                         f"{counts['error']} with errors",
                 details={**counts, **result})
    db.commit()
    batch_store.delete(payload.batch_id)
    return {"batch_id": payload.batch_id, "summary": counts, "result": result,
            "rows": [p.to_response() for p in plans]}
