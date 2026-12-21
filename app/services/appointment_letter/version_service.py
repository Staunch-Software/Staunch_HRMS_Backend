"""Creation of Appointment Letter draft versions."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.appointment_letter import (
    LETTER_DRAFT,
    LETTER_REJECTED,
    AppointmentLetter,
    AppointmentLetterVersion,
)


class AppointmentLetterVersionError(ValueError):
    """Raised when a draft version has an invalid correction relationship."""


def create_draft_version(db: Session, version: AppointmentLetterVersion) -> AppointmentLetterVersion:
    """Validate a correction against its locked predecessor and persist the draft."""
    if version.status not in (None, LETTER_DRAFT):
        raise AppointmentLetterVersionError("A new version must be a draft.")
    with db.no_autoflush:
        letter_id = db.execute(
            select(AppointmentLetter.id)
            .where(AppointmentLetter.id == version.letter_id)
            .with_for_update()
        ).scalar_one_or_none()
        highest = db.execute(
            select(func.max(AppointmentLetterVersion.version_number))
            .where(AppointmentLetterVersion.letter_id == version.letter_id)
        ).scalar_one()
        if (
            letter_id is None
            or not isinstance(version.version_number, int)
            or version.version_number <= 0
            or (highest is not None and version.version_number <= highest)
        ):
            raise AppointmentLetterVersionError(
                "A draft requires an existing letter and a strictly increasing version number."
            )
        if highest is not None and version.supersedes_version_id is None:
            raise AppointmentLetterVersionError(
                "A correction must supersede a rejected version of the same letter."
            )
        if version.supersedes_version_id is not None:
            predecessor = db.execute(
                select(
                    AppointmentLetterVersion.letter_id,
                    AppointmentLetterVersion.version_number,
                    AppointmentLetterVersion.status,
                )
                .where(AppointmentLetterVersion.id == version.supersedes_version_id)
                .with_for_update()
            ).one_or_none()
            if (
                predecessor is None
                or predecessor.letter_id != version.letter_id
                or predecessor.status != LETTER_REJECTED
                or version.version_number <= predecessor.version_number
            ):
                raise AppointmentLetterVersionError(
                    "A correction must supersede a rejected, lower-numbered version of the same letter."
                )
    db.add(version)
    db.flush()
    return version
