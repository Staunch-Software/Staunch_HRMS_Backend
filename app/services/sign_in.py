"""This customer's sign-in options (Settings > Sign-in), for the login page
and the sign-in endpoints."""
import re
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from app.core.tenancy import integration_settings
from app.models.sign_in import SignInSettings

GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")


class SignInUnavailable(Exception):
    """The sign-in method is switched off or not set up for this customer."""


@dataclass(frozen=True)
class MicrosoftConfig:
    tenant_id: str
    client_id: str


def current(db: Session) -> Optional[SignInSettings]:
    return db.query(SignInSettings).order_by(SignInSettings.id).first()


def ensure(db: Session) -> SignInSettings:
    row = current(db)
    if row is None:
        row = SignInSettings(microsoft_enabled=False, email_code_enabled=False, guest_accounts_enabled=False)
        db.add(row)
        db.flush()
    return row


def parse_domains(value: Optional[str]) -> list[str]:
    return [d for d in (part.strip().lower().lstrip("@") for part in (value or "").split(",")) if d]


def microsoft_config(db: Session) -> Optional[MicrosoftConfig]:
    row = current(db)
    if row is None or not row.microsoft_enabled or not row.microsoft_tenant_id or not row.microsoft_client_id:
        return None
    return MicrosoftConfig(tenant_id=row.microsoft_tenant_id.lower(), client_id=row.microsoft_client_id.lower())


def require_microsoft(db: Session) -> MicrosoftConfig:
    config = microsoft_config(db)
    if config is None:
        raise SignInUnavailable("Microsoft sign-in is not set up for this company.")
    return config


def email_code_enabled(db: Session) -> bool:
    row = current(db)
    return bool(row and row.email_code_enabled)


def outlook_connected(db: Session) -> bool:
    """Guest invitations are sent through the Microsoft app of Settings > Integrations > Outlook."""
    cfg = integration_settings(db)
    return bool(cfg.EMAIL_OAUTH_TENANT_ID.strip() and cfg.EMAIL_OAUTH_CLIENT_ID.strip()
                and cfg.EMAIL_OAUTH_CLIENT_SECRET)


def guest_accounts_enabled(db: Session) -> bool:
    row = current(db)
    return bool(row and row.guest_accounts_enabled and microsoft_config(db) is not None)


def is_company_email(db: Session, email: str) -> bool:
    row = current(db)
    domains = parse_domains(row.work_email_domains if row else None)
    return "@" in email and email.rsplit("@", 1)[-1].lower() in domains


def public_options(db: Session) -> dict:
    """What the login page may offer. Only public values: the Microsoft IDs
    are needed by the browser to start Microsoft sign-in."""
    microsoft = microsoft_config(db)
    return {
        "microsoft": {"tenant_id": microsoft.tenant_id, "client_id": microsoft.client_id} if microsoft else None,
        "email_code": email_code_enabled(db),
        "guest_accounts": guest_accounts_enabled(db),
    }
