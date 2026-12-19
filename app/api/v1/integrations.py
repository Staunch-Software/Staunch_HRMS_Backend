"""Settings > Integrations: this customer's own ICICI, Matrix COSEC and
Microsoft 365 settings. Secrets are write-only: the page only learns whether
one is saved. Every change is recorded in Activity History without values."""
import ipaddress
from datetime import date
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core import tenancy
from app.core.config import settings as app_settings
from app.core.db import get_db
from app.core.security import require_hr
from app.models.integration import AttendanceIntegration, BankIntegration, OutlookIntegration
from app.models.user import AdminUser
from app.schemas.integrations import (
    AttendanceIntegrationRead, AttendanceIntegrationUpdate, AttendanceTestResult, BankIntegrationRead,
    BankIntegrationUpdate, CallbackTokenRead, CertificateInfo, GeneratedKeysRead, GenerateKeysRequest,
    IntegrationsRead, OutlookIntegrationRead, OutlookIntegrationUpdate, ServerDefaults,
)
from app.services import audit, integrations
from app.services.icici_api.client import missing_config_fields
from app.services.payroll_settings import payslip_settings

router = APIRouter(tags=["integrations"])

ICICI_HOST_SUFFIX = ".icicibank.com"
BANK_REQUIRED = ("api_key", "corp_id", "user_id", "aggr_id", "aggr_name", "urn")


def _clean(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value or None


def _public_https_url(value: Optional[str], label: str, host_suffix: Optional[str] = None) -> Optional[str]:
    value = _clean(value)
    if value is None:
        return None
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        raise HTTPException(status_code=400, detail=f"{label} must start with https://")
    if host_suffix and not host.endswith(host_suffix):
        raise HTTPException(status_code=400, detail=f"{label} must be an ICICI Bank address (*{host_suffix}).")
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip:
        raise HTTPException(status_code=400, detail=f"{label} must use a host name, not an IP address.")
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal") or "." not in host:
        raise HTTPException(status_code=400, detail=f"{label} must be a public internet address.")
    return value.rstrip("/")


def _certificate(pem: Optional[str]) -> Optional[CertificateInfo]:
    summary = integrations.certificate_summary(pem)
    return CertificateInfo(**summary) if summary else None


def _bank_read(row: BankIntegration) -> BankIntegrationRead:
    return BankIntegrationRead(
        enabled=row.enabled, corp_id=row.corp_id, user_id=row.user_id, aggr_id=row.aggr_id,
        aggr_name=row.aggr_name, urn=row.urn, base_url=row.base_url, encryption_enabled=row.encryption_enabled,
        callback_allowed_ips=row.callback_allowed_ips, has_api_key=bool(row.api_key),
        has_private_key=bool(row.client_private_key_pem), has_callback_token=bool(row.callback_token),
        bank_certificate=_certificate(row.bank_certificate_pem),
        client_certificate=_certificate(row.client_certificate_pem))


def _attendance_read(row: AttendanceIntegration) -> AttendanceIntegrationRead:
    return AttendanceIntegrationRead(enabled=row.enabled, base_url=row.base_url, username=row.username,
                                     timeout_seconds=row.timeout_seconds or 30.0, has_password=bool(row.password))


def _outlook_read(row: OutlookIntegration) -> OutlookIntegrationRead:
    return OutlookIntegrationRead(enabled=row.enabled, directory_id=row.directory_id, client_id=row.client_id,
                                  has_client_secret=bool(row.client_secret))


def _server_defaults() -> ServerDefaults:
    tenant = tenancy.current_tenant()
    if tenancy.is_multi_tenant() and not (tenant and tenant.env_integrations):
        return ServerDefaults()
    s = app_settings
    return ServerDefaults(
        bank=not missing_config_fields(s), attendance=bool(s.MATRIX_API_USERNAME),
        outlook=s.EMAIL_SMTP_AUTH_MODE.strip().upper() == "OAUTH2" and bool(s.EMAIL_OAUTH_CLIENT_ID))


def _callback_url(token: str) -> str:
    return f"{tenancy.public_base_url().rstrip('/')}{app_settings.API_V1_PREFIX}/icici/callback/{token}"


def _set_secret(row, attr: str, value: Optional[str]) -> bool:
    if value is None:
        return False
    setattr(row, attr, value.strip() or None)
    return True


def _record(db: Session, user: AdminUser, action: str, summary: str, fields: list[str]) -> None:
    audit.record(db, user, action, entity_type="integration", summary=summary,
                 details={"fields": ", ".join(sorted(fields)) or "none"})


@router.get("/settings/integrations", response_model=IntegrationsRead)
def get_integrations(db: Session = Depends(get_db)):
    bank = integrations.ensure(db, BankIntegration)
    attendance = integrations.ensure(db, AttendanceIntegration)
    outlook = integrations.ensure(db, OutlookIntegration)
    db.commit()
    return IntegrationsRead(bank=_bank_read(bank), attendance=_attendance_read(attendance),
                            outlook=_outlook_read(outlook), server_defaults=_server_defaults(),
                            callback_url_hint=_callback_url("<token>"))


@router.put("/settings/integrations/bank", response_model=BankIntegrationRead)
def update_bank(payload: BankIntegrationUpdate, db: Session = Depends(get_db),
                user: AdminUser = Depends(require_hr)):
    row = integrations.ensure(db, BankIntegration)
    changed = []
    for field in ("corp_id", "user_id", "aggr_id", "aggr_name", "urn", "callback_allowed_ips"):
        value = _clean(getattr(payload, field))
        if value != getattr(row, field):
            setattr(row, field, value)
            changed.append(field)
    base_url = _public_https_url(payload.base_url, "ICICI address", ICICI_HOST_SUFFIX)
    if base_url != row.base_url:
        row.base_url = base_url
        changed.append("base_url")
    if payload.encryption_enabled != row.encryption_enabled:
        row.encryption_enabled = payload.encryption_enabled
        changed.append("encryption_enabled")
    if _set_secret(row, "api_key", payload.api_key):
        changed.append("api_key")
    if payload.bank_certificate is not None:
        try:
            row.bank_certificate_pem = (integrations.normalize_bank_certificate(payload.bank_certificate)
                                        if payload.bank_certificate.strip() else None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        changed.append("bank_certificate")
    if payload.enabled:
        missing = [f for f in BANK_REQUIRED if not getattr(row, f)]
        if row.encryption_enabled and not (row.bank_certificate_pem and row.client_private_key_pem):
            missing.append("bank certificate and our key pair (needed for encryption)")
        if missing:
            raise HTTPException(status_code=400, detail="Fill these before switching ICICI on: " + ", ".join(missing))
    if payload.enabled != row.enabled:
        row.enabled = payload.enabled
        changed.append("enabled")
    row.updated_by = user.username
    _record(db, user, "integration.bank", f"ICICI integration {'on' if row.enabled else 'off'}; changed: "
            f"{', '.join(changed) or 'nothing'}", changed)
    db.commit()
    return _bank_read(row)


@router.post("/settings/integrations/bank/keys", response_model=GeneratedKeysRead)
def generate_bank_keys(payload: GenerateKeysRequest, db: Session = Depends(get_db),
                       user: AdminUser = Depends(require_hr)):
    row = integrations.ensure(db, BankIntegration)
    if row.client_private_key_pem and not payload.replace:
        raise HTTPException(status_code=409, detail="A key pair already exists. Replacing it breaks the "
                            "certificate ICICI already has; confirm to replace.")
    common_name = _clean(payload.common_name)
    if common_name is None:
        tenant = tenancy.current_tenant()
        common_name = (tenant.primary_host if tenant and tenant.primary_host else None) or \
            (urlparse(tenancy.public_base_url()).hostname or "hrms")
    organization = payslip_settings(db).company_name or "HRMS customer"
    keys = integrations.generate_client_keys(common_name, organization)
    row.client_private_key_pem = keys.private_key_pem
    row.client_certificate_pem = keys.certificate_pem
    row.updated_by = user.username
    _record(db, user, "integration.bank_keys", f"New 4096-bit key pair for ICICI (CN={common_name}, "
            f"SHA-256 {keys.fingerprint[:23]}...)", ["client_private_key", "client_certificate"])
    db.commit()
    return GeneratedKeysRead(certificate_pem=keys.certificate_pem, fingerprint=keys.fingerprint,
                             valid_until=keys.valid_until.isoformat())


@router.get("/settings/integrations/bank/certificate")
def download_client_certificate(db: Session = Depends(get_db)):
    row = integrations.ensure(db, BankIntegration)
    if not row.client_certificate_pem:
        raise HTTPException(status_code=404, detail="No key pair yet. Generate one first.")
    return Response(row.client_certificate_pem, media_type="application/x-x509-ca-cert",
                    headers={"Content-Disposition": 'attachment; filename="icici_public_certificate.cer"'})


@router.post("/settings/integrations/bank/callback-token", response_model=CallbackTokenRead)
def new_callback_token(db: Session = Depends(get_db), user: AdminUser = Depends(require_hr)):
    """Shown once: the full callback URL to give ICICI. A new one replaces
    the old, so ICICI must be told the new URL."""
    row = integrations.ensure(db, BankIntegration)
    token = integrations.new_callback_token()
    row.callback_token = token
    row.updated_by = user.username
    _record(db, user, "integration.bank_callback", "New ICICI callback URL issued", ["callback_token"])
    db.commit()
    return CallbackTokenRead(callback_url=_callback_url(token))


@router.put("/settings/integrations/attendance", response_model=AttendanceIntegrationRead)
def update_attendance(payload: AttendanceIntegrationUpdate, db: Session = Depends(get_db),
                      user: AdminUser = Depends(require_hr)):
    row = integrations.ensure(db, AttendanceIntegration)
    changed = []
    base_url = _public_https_url(payload.base_url, "Matrix COSEC address")
    for field, value in (("base_url", base_url), ("username", _clean(payload.username)),
                         ("timeout_seconds", payload.timeout_seconds)):
        if value != getattr(row, field):
            setattr(row, field, value)
            changed.append(field)
    if _set_secret(row, "password", payload.password):
        changed.append("password")
    if payload.enabled and not (row.base_url and row.username and row.password):
        raise HTTPException(status_code=400, detail="Address, username and password are needed to switch "
                            "Matrix COSEC on.")
    if payload.enabled != row.enabled:
        row.enabled = payload.enabled
        changed.append("enabled")
    row.updated_by = user.username
    _record(db, user, "integration.attendance", f"Matrix COSEC integration {'on' if row.enabled else 'off'}; "
            f"changed: {', '.join(changed) or 'nothing'}", changed)
    db.commit()
    return _attendance_read(row)


@router.post("/settings/integrations/attendance/test", response_model=AttendanceTestResult)
def test_attendance(db: Session = Depends(get_db)):
    from app.services.attendance.matrix_client import MatrixClient

    row = integrations.ensure(db, AttendanceIntegration)
    if not (row.base_url and row.username and row.password):
        return AttendanceTestResult(ok=False, message="Save the address, username and password first.")
    client = MatrixClient(base_url=row.base_url, username=row.username, password=row.password,
                          timeout=row.timeout_seconds or 30.0)
    try:
        records = client.fetch_day_raw(date.today())
    except Exception as exc:
        return AttendanceTestResult(ok=False, message=f"Matrix COSEC did not answer correctly: {exc}"[:500])
    return AttendanceTestResult(ok=True, records=len(records),
                                message=f"Connected. {len(records)} punch record(s) received today.")


@router.put("/settings/integrations/outlook", response_model=OutlookIntegrationRead)
def update_outlook(payload: OutlookIntegrationUpdate, db: Session = Depends(get_db),
                   user: AdminUser = Depends(require_hr)):
    row = integrations.ensure(db, OutlookIntegration)
    changed = []
    for field in ("directory_id", "client_id"):
        value = _clean(getattr(payload, field))
        if value != getattr(row, field):
            setattr(row, field, value)
            changed.append(field)
    if _set_secret(row, "client_secret", payload.client_secret):
        changed.append("client_secret")
    if payload.enabled and not (row.directory_id and row.client_id and row.client_secret):
        raise HTTPException(status_code=400, detail="Directory (tenant) ID, application (client) ID and "
                            "client secret are needed to switch Microsoft 365 sign-in on.")
    if payload.enabled != row.enabled:
        row.enabled = payload.enabled
        changed.append("enabled")
    row.updated_by = user.username
    _record(db, user, "integration.outlook", f"Microsoft 365 email sign-in {'on' if row.enabled else 'off'}; "
            f"changed: {', '.join(changed) or 'nothing'}", changed)
    db.commit()
    return _outlook_read(row)
