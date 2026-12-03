"""Email settings: read with defaults, ensure the singleton row, and
recipient address helpers."""
from types import SimpleNamespace
from typing import Optional

from sqlalchemy.orm import Session

from app.models.email import EMAIL_DEFAULTS, EmailSettings
from app.models.employee import Employee
from app.models.user import AdminUser


def email_settings(db: Session):
    """The settings row, or an unsaved object with the defaults."""
    row = db.query(EmailSettings).order_by(EmailSettings.id).first()
    if row is not None:
        return row
    return SimpleNamespace(**EMAIL_DEFAULTS, password=None, last_manager_reminder_on=None,
                           last_hr_summary_on=None, updated_at=None)


def ensure_email_settings(db: Session) -> EmailSettings:
    row = db.query(EmailSettings).order_by(EmailSettings.id).first()
    if row is None:
        row = EmailSettings(**EMAIL_DEFAULTS)
        db.add(row)
        db.flush()
    return row


def is_configured(settings) -> bool:
    return bool(settings.host and settings.port and (settings.from_address or settings.username))


def can_send(settings) -> bool:
    return bool(settings.enabled) and is_configured(settings)


def _clean(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value if "@" in value else None


def employee_email(employee: Optional[Employee]) -> Optional[str]:
    if employee is None:
        return None
    return _clean(employee.work_email) or _clean(employee.personal_email)


def user_email(db: Session, user_id: Optional[int]) -> tuple[Optional[str], Optional[int]]:
    """(address, employee id) for a login: its employee's email, or the
    username when that is an email address."""
    if user_id is None:
        return None, None
    user = db.get(AdminUser, user_id)
    if user is None or not user.is_active:
        return None, None
    if user.employee_id is not None:
        address = employee_email(user.employee)
        if address:
            return address, user.employee_id
    return _clean(user.username), user.employee_id
