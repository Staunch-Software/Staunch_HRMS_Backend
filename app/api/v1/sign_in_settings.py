"""Settings > Sign-in: how this customer's people may sign in. Password
sign-in is always on; Microsoft uses the customer's own Entra app."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core import tenancy
from app.core.db import get_db
from app.core.security import require_hr
from app.models.user import AdminUser
from app.schemas.sign_in import SignInSettingsRead, SignInSettingsUpdate
from app.services import audit
from app.services import sign_in as service

router = APIRouter(prefix="/settings/sign-in", tags=["settings"], dependencies=[Depends(require_hr)])

FIELDS = ["microsoft_enabled", "microsoft_tenant_id", "microsoft_client_id", "work_email_domains",
          "email_code_enabled", "guest_accounts_enabled"]


def _redirect_uri() -> Optional[str]:
    try:
        return f"{tenancy.public_base_url().rstrip('/')}/redirect.html"
    except tenancy.TenancyError:
        return None


def _read(db: Session) -> SignInSettingsRead:
    row = service.current(db)
    client_id = row.microsoft_client_id if row else None
    return SignInSettingsRead(
        microsoft_enabled=bool(row and row.microsoft_enabled),
        microsoft_tenant_id=row.microsoft_tenant_id if row else None,
        microsoft_client_id=client_id,
        work_email_domains=service.parse_domains(row.work_email_domains if row else None),
        email_code_enabled=bool(row and row.email_code_enabled),
        guest_accounts_enabled=bool(row and row.guest_accounts_enabled),
        redirect_uri=_redirect_uri(),
        api_scope=f"api://{client_id}/access_as_user" if client_id else None,
        outlook_connected=service.outlook_connected(db),
        updated_by=row.updated_by if row else None,
    )


def _guid(value: Optional[str], label: str) -> Optional[str]:
    value = (value or "").strip().lower() or None
    if value is not None and not service.GUID.match(value):
        raise HTTPException(status_code=422, detail=f"{label} must look like 00000000-0000-0000-0000-000000000000.")
    return value


@router.get("", response_model=SignInSettingsRead)
def get_sign_in_settings(db: Session = Depends(get_db)):
    return _read(db)


@router.put("", response_model=SignInSettingsRead)
def update_sign_in_settings(payload: SignInSettingsUpdate, db: Session = Depends(get_db),
                            user: AdminUser = Depends(require_hr)):
    tenant_id = _guid(payload.microsoft_tenant_id, "Directory (tenant) ID")
    client_id = _guid(payload.microsoft_client_id, "Application (client) ID")
    domains = list(dict.fromkeys(d.strip().lower().lstrip("@") for d in payload.work_email_domains if d.strip()))
    bad = [d for d in domains if not service.DOMAIN.match(d)]
    if bad:
        raise HTTPException(status_code=422, detail=f"Not a valid email domain: {', '.join(bad)}")
    if payload.microsoft_enabled and not (tenant_id and client_id):
        raise HTTPException(status_code=422,
                            detail="Enter the Directory (tenant) ID and Application (client) ID to turn on Microsoft sign-in.")
    if payload.guest_accounts_enabled and not payload.microsoft_enabled:
        raise HTTPException(status_code=422, detail="Turn on Microsoft sign-in before Microsoft guest accounts.")
    if payload.guest_accounts_enabled and not service.outlook_connected(db):
        raise HTTPException(status_code=422, detail="Guest invitations are sent through your Microsoft app: "
                                                    "connect it on Settings > Integrations > Outlook first.")

    row = service.ensure(db)
    before = audit.snapshot(row, fields=FIELDS)
    row.microsoft_enabled = payload.microsoft_enabled
    row.microsoft_tenant_id, row.microsoft_client_id = tenant_id, client_id
    row.work_email_domains = ",".join(domains) or None
    row.email_code_enabled = payload.email_code_enabled
    row.guest_accounts_enabled = payload.guest_accounts_enabled
    row.updated_by = user.username
    diff = audit.changes(before, audit.snapshot(row, fields=FIELDS))
    if diff:
        audit.record(db, user, "sign_in_settings.update", entity_type="sign_in_settings",
                     summary=f"Changed sign-in settings: {', '.join(diff)}", details=diff)
    db.commit()
    return _read(db)
