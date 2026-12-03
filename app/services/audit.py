"""Activity history helper. Every feature that changes HR data, decides a
request or reveals sensitive data calls `record` in the same transaction as
the change (it adds the row and does not commit).

    from app.services import audit
    audit.record(db, user, "leave.approve", entity_type="leave_application",
                 entity_id=application.id, employee_id=application.employee_id,
                 summary="Approved CL 2 days (12-13 Nov)")

Action names are dotted "<entity>.<verb>". Use `changes(before, after)` to
build the details of an update. Never put full Aadhaar, PAN or account
numbers into summary or details; use the masked forms.
"""
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.models.audit import AuditLog

SENSITIVE_FIELDS = frozenset({
    "aadhaar_number", "pan_number", "account_number", "debit_account_number", "hashed_password", "password",
})


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def changes(before: Mapping[str, Any], after: Mapping[str, Any], fields: Optional[Iterable[str]] = None) -> dict:
    """{"field": {"from": old, "to": new}} for the fields that differ. Values
    of sensitive fields are replaced by "changed"."""
    keys = list(fields) if fields is not None else sorted(set(before) | set(after))
    diff = {}
    for key in keys:
        old, new = before.get(key), after.get(key)
        if _plain(old) == _plain(new):
            continue
        if key in SENSITIVE_FIELDS:
            diff[key] = {"from": None, "to": "changed"}
        else:
            diff[key] = {"from": _plain(old), "to": _plain(new)}
    return diff


def _snap_value(value: Any) -> Any:
    if isinstance(value, float):
        value = Decimal(str(value))
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def snapshot(obj, fields: Optional[Iterable[str]] = None, exclude: Iterable[str] = ("created_at", "updated_at")) -> dict:
    """Column values of a model instance, normalised so that `changes` compares
    5000 and 5000.00 as equal. Pass to `changes` before and after an update."""
    if obj is None:
        return {}
    if fields is not None:
        names = list(fields)
    else:
        names = [a.key for a in sa_inspect(obj).mapper.column_attrs if a.key not in exclude]
    return {name: _snap_value(getattr(obj, name, None)) for name in names}


def record(db: Session, actor, action: str, *, entity_type: str, summary: str, entity_id: Any = None,
           employee_id: Optional[int] = None, details: Optional[Mapping[str, Any]] = None,
           ip_address: Optional[str] = None) -> AuditLog:
    """Adds an activity entry to the session (no commit). `actor` is the
    AdminUser doing it, or None for the system (scheduler, startup jobs)."""
    entry = AuditLog(
        actor_user_id=getattr(actor, "id", None),
        actor_username=getattr(actor, "username", None) or ("system" if actor is None else None),
        action=action,
        entity_type=entity_type,
        entity_id=None if entity_id is None else str(entity_id),
        employee_id=employee_id,
        summary=summary,
        details=dict(details) if details else None,
        ip_address=ip_address,
    )
    db.add(entry)
    return entry
