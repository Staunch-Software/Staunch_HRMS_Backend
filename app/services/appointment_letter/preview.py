"""Generate, review and submit the exact stored draft PDF."""

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from jose import JWTError, jwt
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.appointment_letter import (
    LETTER_PENDING_MANAGER,
    SOURCE_TEMPLATE,
    AppointmentLetterEvent,
    AppointmentLetterVersion,
)
from app.models.employee import Employee
from app.models.notification import Notification
from app.models.payroll_settings import PayslipSettings
from app.models.user import ROLE_HR, AdminUser
from app.services import audit
from app.services.appointment_letter.render import render_appointment_letter_version_pdf
from app.services.appointment_letter.storage import (
    AppointmentLetterStorageError,
    _safe_pdf_filename,
    _write_and_attach,
    lock_draft_version,
    read_appointment_letter_pdf,
    snapshot_checksum,
)
from app.services.appointment_letter.template_service import verify_template_snapshot
from app.services.notifications import user_id_for_employee
from app.services.reporting import employee_full_name


@dataclass(frozen=True)
class AppointmentLetterPreview:
    pdf_bytes: bytes
    storage_key: str
    sha256: str
    token: str


def _preview_signing_key() -> bytes:
    return hmac.new(
        settings.JWT_SECRET_KEY.encode("utf-8"),
        b"appointment-letter-preview-v1",
        hashlib.sha256,
    ).digest()


def _preview_claims(version: AppointmentLetterVersion, actor: AdminUser) -> dict:
    return {
        "purpose": "appointment-letter-preview",
        "version_id": version.id,
        "letter_id": version.letter_id,
        "version_number": version.version_number,
        "supersedes_version_id": version.supersedes_version_id,
        "preview_revision": version.preview_revision,
        "actor_id": actor.id,
        "token_version": actor.token_version or 0,
        "storage_key": version.pdf_storage_key,
        "filename": version.pdf_filename,
        "mime_type": version.pdf_mime_type,
        "size_bytes": version.pdf_size_bytes,
        "pdf_sha256": version.pdf_sha256,
        "snapshot_sha256": version.pdf_snapshot_sha256,
    }


def _require_hr(actor: AdminUser) -> None:
    if actor.role != ROLE_HR or not actor.is_active or actor.id is None:
        raise AppointmentLetterStorageError("An active HR user is required.")


def generate_draft_pdf(
    db: Session, version_id: int, settings: PayslipSettings, filename: str
) -> AppointmentLetterVersion:
    """Render the approved template and atomically attach the result to a draft."""
    safe_name = _safe_pdf_filename(filename)
    version = lock_draft_version(db, version_id)
    if version.source_type != SOURCE_TEMPLATE:
        raise AppointmentLetterStorageError("Only template-based drafts can be generated.")
    pdf = render_appointment_letter_version_pdf(db, version, settings)
    return _write_and_attach(db, version, pdf, safe_name)


def preview_draft_pdf(
    db: Session, version_id: int, actor: AdminUser
) -> AppointmentLetterPreview:
    """Return stored bytes and identifiers for a later optimistic submission."""
    _require_hr(actor)
    version = lock_draft_version(db, version_id)
    if version.source_type == SOURCE_TEMPLATE:
        verify_template_snapshot(db, version)
    binding = snapshot_checksum(version)
    if not version.pdf_snapshot_sha256 or not hmac.compare_digest(
        binding, version.pdf_snapshot_sha256
    ):
        raise AppointmentLetterStorageError(
            "The PDF is stale; generate or upload and review a new draft PDF."
        )
    pdf = read_appointment_letter_pdf(db, version)
    claims = _preview_claims(version, actor)
    claims["exp"] = datetime.now(timezone.utc) + timedelta(minutes=30)
    token = jwt.encode(claims, _preview_signing_key(), algorithm="HS256")
    return AppointmentLetterPreview(pdf, version.pdf_storage_key, version.pdf_sha256, token)


def submit_previewed_draft(
    db: Session,
    version_id: int,
    actor: AdminUser,
    manager_employee_id: int,
    preview_token: str,
) -> AppointmentLetterVersion:
    """Submit only the verified PDF identified by the HR preview; never render."""
    _require_hr(actor)
    version = lock_draft_version(db, version_id)
    if version.source_type == SOURCE_TEMPLATE:
        verify_template_snapshot(db, version)
    if not version.pdf_snapshot_sha256 or not hmac.compare_digest(
        snapshot_checksum(version), version.pdf_snapshot_sha256
    ):
        raise AppointmentLetterStorageError(
            "The draft snapshots changed; generate or upload and review a new PDF."
        )
    try:
        if not isinstance(preview_token, str):
            raise AppointmentLetterStorageError("A valid PDF preview token is required.")
        claims = jwt.decode(
            preview_token, _preview_signing_key(), algorithms=["HS256"],
            options={"require_exp": True},
        )
    except JWTError as exc:
        raise AppointmentLetterStorageError(
            "The PDF preview token is invalid or expired; review it again."
        ) from exc
    if any(claims.get(key) != value for key, value in _preview_claims(version, actor).items()):
        raise AppointmentLetterStorageError("The PDF preview is stale; review it again.")
    read_appointment_letter_pdf(db, version)
    if db.get(Employee, manager_employee_id) is None:
        raise AppointmentLetterStorageError("The assigned manager employee does not exist.")
    if manager_employee_id == version.letter.employee_id:
        raise AppointmentLetterStorageError("An employee cannot be assigned to approve their own letter.")
    version.assigned_manager_employee_id = manager_employee_id
    version.submitted_at = datetime.now(timezone.utc)
    version.status = LETTER_PENDING_MANAGER
    db.add(
        AppointmentLetterEvent(
            version_id=version.id,
            actor_user_id=actor.id,
            actor_username=actor.username,
            action="SUBMITTED",
            from_status="DRAFT",
            to_status=LETTER_PENDING_MANAGER,
        )
    )
    audit.record(
        db, actor, "appointment_letter.submitted",
        entity_type="appointment_letter_version", entity_id=version.id,
        employee_id=version.letter.employee_id,
        summary=f"Submitted Appointment Letter version {version.version_number}",
    )
    approver_user_id = user_id_for_employee(db, manager_employee_id)
    if approver_user_id is not None:
        db.add(Notification(
            user_id=approver_user_id, type="APPOINTMENT_LETTER_REVIEW",
            title="An appointment letter needs your approval",
            message=f"Review the appointment letter for {employee_full_name(version.letter.employee) or 'an employee'} "
                    "in Team Approvals.",
        ))
    db.flush()
    return version
