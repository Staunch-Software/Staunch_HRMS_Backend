"""Controlled, idempotent provisioning of the initial approved Appointment Letter template.

The template is created as a DRAFT and approved by a named, active HR login,
exactly like any other template: the approver, approval time and SHA-256 are
stored on the template and an audit entry is written. Nothing here invents an
approval; without an approving HR account the template is not made available.
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.appointment_letter import (
    TEMPLATE_APPROVED,
    TEMPLATE_DRAFT,
    AppointmentLetterTemplate,
)
from app.models.payroll_settings import PayslipSettings
from app.models.user import ROLE_HR, AdminUser
from app.services import audit
from app.services.appointment_letter.render import (
    AppointmentLetterRenderError,
    _render_approved_template,
    _template_context,
)

TEMPLATE_CODE = "STANDARD_APPOINTMENT_LETTER"
TEMPLATE_NAME = "Standard Appointment Letter"
TEMPLATE_FILE = Path(__file__).resolve().parent / "templates" / "standard_appointment_letter_v1.html"


class TemplateProvisioningError(RuntimeError):
    """Raised when the template cannot be provisioned safely."""


@dataclass(frozen=True)
class ProvisioningResult:
    template: AppointmentLetterTemplate
    action: str  # "created", "approved" or "unchanged"


def load_template_content() -> str:
    return TEMPLATE_FILE.read_text(encoding="utf-8")


SAMPLE_EMPLOYEE = {
    "name": "Sample Employee", "employee_code": "SAMPLE", "designation": "Designation",
    "department": "Department", "joining_date": "2025-01-01", "work_location": "Location",
    "employment_type": "Full-time", "reporting_manager": "Manager",
}
SAMPLE_COMPENSATION = {
    "structure_version": 1, "currency": "INR", "monthly_total": "1.00", "annual_total": "12.00",
    "gross_monthly": "1.00", "gross_annual": "12.00",
    "earnings": [{"name": "Basic Salary", "monthly": "1.00", "annual": "12.00"}],
}
SAMPLE_TERMS = {
    "issue_date": "2025-01-01", "probation_period": "N/A", "notice_period": "N/A",
    "authorized_signatory_name": "Signatory", "authorized_signatory_title": "Title",
}


def standard_template_status(db: Session) -> AppointmentLetterTemplate | None:
    """The approved template holding the current standard wording, if HR has approved it."""
    digest = hashlib.sha256(load_template_content().encode("utf-8")).hexdigest()
    return (db.query(AppointmentLetterTemplate)
            .filter(AppointmentLetterTemplate.template_code == TEMPLATE_CODE,
                    AppointmentLetterTemplate.content_sha256 == digest,
                    AppointmentLetterTemplate.status == TEMPLATE_APPROVED)
            .first())


def _validate_renders(content: str) -> None:
    """Dry-run the template through the same guarded renderer used for letters."""
    sample = _template_context(SAMPLE_EMPLOYEE, SAMPLE_COMPENSATION, SAMPLE_TERMS,
                               PayslipSettings(company_name="Sample Company"))
    try:
        _render_approved_template(content, context=sample)
    except AppointmentLetterRenderError as exc:
        raise TemplateProvisioningError(f"The template is not render-compatible: {exc}") from exc


def provision_initial_template(
    db: Session, approver: AdminUser, *, content: str | None = None
) -> ProvisioningResult:
    """Create and approve the initial template once; later calls change nothing.

    Does not commit. Re-running with unchanged content is a no-op; changed content
    becomes a new template version. Earlier versions are left as they are.
    """
    if approver is None or approver.role != ROLE_HR or not approver.is_active or approver.id is None:
        raise TemplateProvisioningError("An active HR login is required to approve the template.")
    content = load_template_content() if content is None else content
    if not content.strip():
        raise TemplateProvisioningError("The template content is empty.")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()

    existing = (
        db.query(AppointmentLetterTemplate)
        .filter(
            AppointmentLetterTemplate.template_code == TEMPLATE_CODE,
            AppointmentLetterTemplate.content_sha256 == digest,
        )
        .with_for_update()
        .first()
    )
    if existing is not None and existing.status != TEMPLATE_DRAFT:
        return ProvisioningResult(existing, "unchanged")

    _validate_renders(content)
    action = "approved"
    if existing is None:
        highest = db.query(func.max(AppointmentLetterTemplate.version_number)).filter(
            AppointmentLetterTemplate.template_code == TEMPLATE_CODE
        ).scalar() or 0
        existing = AppointmentLetterTemplate(
            template_code=TEMPLATE_CODE, name=TEMPLATE_NAME, version_number=highest + 1,
            content=content, content_sha256=digest, status=TEMPLATE_DRAFT,
            created_by_user_id=approver.id,
        )
        db.add(existing)
        db.flush()
        action = "created"
    existing.status = TEMPLATE_APPROVED
    existing.approved_by_user_id = approver.id
    existing.approved_by_username = approver.username
    existing.approved_at = datetime.now(timezone.utc)
    db.flush()
    audit.record(
        db, approver, "appointment_letter.template_provisioned",
        entity_type="appointment_letter_template", entity_id=existing.id,
        summary=f"Approved {TEMPLATE_NAME} version {existing.version_number}",
        details={"template_code": TEMPLATE_CODE, "version": existing.version_number, "sha256": digest},
    )
    return ProvisioningResult(existing, "created" if action == "created" else "approved")
