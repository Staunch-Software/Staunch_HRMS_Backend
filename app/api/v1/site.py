"""What the web and mobile app need before sign-in: the company name, which
modules are switched on (menus for modules that are off are hidden) and the
company logo."""
from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.modules import enabled_modules
from app.services.payroll_settings import payslip_settings
from app.services.payslip.render import logo_bytes

router = APIRouter(tags=["site"])


@router.get("/site")
def read_site(db: Session = Depends(get_db)):
    return {"company_name": payslip_settings(db).company_name, "modules": enabled_modules()}


@router.get("/site/logo")
def read_site_logo(db: Session = Depends(get_db)):
    data, mime = logo_bytes(payslip_settings(db))
    return Response(content=data, media_type=mime, headers={"Cache-Control": "public, max-age=3600"})
