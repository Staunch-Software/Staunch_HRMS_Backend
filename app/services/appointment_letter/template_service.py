"""Selection and snapshotting of approved Appointment Letter templates."""

import hashlib
import hmac

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.appointment_letter import (
    LETTER_DRAFT,
    SOURCE_TEMPLATE,
    TEMPLATE_APPROVED,
    TEMPLATE_RETIRED,
    AppointmentLetterTemplate,
    AppointmentLetterVersion,
)


class AppointmentLetterTemplateError(ValueError):
    """Raised when an Appointment Letter template cannot be selected safely."""


def snapshot_approved_template(
    db: Session,
    version: AppointmentLetterVersion,
    template_id: int,
) -> AppointmentLetterVersion:
    """Copy the selected approved template into a draft version without committing."""
    if version.status != LETTER_DRAFT:
        raise AppointmentLetterTemplateError(
            "A template can only be selected for a draft Appointment Letter version."
        )
    if version.source_type != SOURCE_TEMPLATE:
        raise AppointmentLetterTemplateError(
            "Only template-based Appointment Letter versions can select a template."
        )
    with db.no_autoflush:
        template = (
            db.execute(
                select(
                    AppointmentLetterTemplate.id,
                    AppointmentLetterTemplate.version_number,
                    AppointmentLetterTemplate.content,
                    AppointmentLetterTemplate.content_sha256,
                    AppointmentLetterTemplate.approved_at,
                    AppointmentLetterTemplate.approved_by_username,
                )
                .where(
                    AppointmentLetterTemplate.id == template_id,
                    AppointmentLetterTemplate.status == TEMPLATE_APPROVED,
                )
                .with_for_update()
            ).one_or_none()
        )
    if (
        template is None
        or template.approved_at is None
        or not template.approved_by_username
        or not template.approved_by_username.strip()
    ):
        raise AppointmentLetterTemplateError(
            "Only an approved, non-retired Appointment Letter template can be selected."
        )
    if not isinstance(template.content, str) or not template.content.strip():
        raise AppointmentLetterTemplateError(
            "The approved Appointment Letter template has no content."
        )

    digest = hashlib.sha256(template.content.encode("utf-8")).hexdigest()
    if not isinstance(template.content_sha256, str) or not hmac.compare_digest(
        digest, template.content_sha256
    ):
        raise AppointmentLetterTemplateError(
            "The approved Appointment Letter template content does not match its SHA-256 hash."
        )

    version.template_id = template.id
    version.template_version_number = template.version_number
    version.template_content_snapshot = template.content
    version.template_content_sha256 = digest
    return version


def verify_template_snapshot(db: Session, version: AppointmentLetterVersion) -> None:
    """Verify a saved snapshot against the immutable approved template record."""
    with db.no_autoflush:
        row = db.execute(
            select(
                AppointmentLetterTemplate.version_number,
                AppointmentLetterTemplate.status,
                AppointmentLetterTemplate.content,
                AppointmentLetterTemplate.content_sha256,
                AppointmentLetterTemplate.approved_at,
                AppointmentLetterTemplate.approved_by_username,
            ).where(AppointmentLetterTemplate.id == version.template_id)
        ).one_or_none()
    if (
        row is None
        or row.status not in (TEMPLATE_APPROVED, TEMPLATE_RETIRED)
        or row.approved_at is None
        or not row.approved_by_username
        or not row.approved_by_username.strip()
        or row.version_number != version.template_version_number
        or row.content != version.template_content_snapshot
        or row.content_sha256 != version.template_content_sha256
        or not isinstance(row.content, str)
        or not isinstance(row.content_sha256, str)
        or not hmac.compare_digest(
            hashlib.sha256(row.content.encode("utf-8")).hexdigest(),
            row.content_sha256,
        )
    ):
        raise AppointmentLetterTemplateError(
            "The saved snapshot does not match an approved Appointment Letter template."
        )
