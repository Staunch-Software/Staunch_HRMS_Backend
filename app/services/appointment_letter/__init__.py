"""Appointment letter rendering services."""

from app.services.appointment_letter.render import (
    render_appointment_letter_pdf,
    render_appointment_letter_version_pdf,
)
from app.services.appointment_letter.storage import (
    AppointmentLetterStorageError,
    read_appointment_letter_pdf,
    reconcile_appointment_letter_orphans,
    replace_draft_appointment_letter_pdf,
    store_appointment_letter_pdf,
)
from app.services.appointment_letter.preview import (
    AppointmentLetterPreview,
    generate_draft_pdf,
    preview_draft_pdf,
    submit_previewed_draft,
)
from app.services.appointment_letter.template_service import (
    AppointmentLetterTemplateError,
    snapshot_approved_template,
)
from app.services.appointment_letter.version_service import (
    AppointmentLetterVersionError,
    create_draft_version,
)

__all__ = [
    "AppointmentLetterStorageError",
    "AppointmentLetterPreview",
    "AppointmentLetterTemplateError",
    "AppointmentLetterVersionError",
    "create_draft_version",
    "read_appointment_letter_pdf",
    "reconcile_appointment_letter_orphans",
    "generate_draft_pdf",
    "preview_draft_pdf",
    "render_appointment_letter_pdf",
    "render_appointment_letter_version_pdf",
    "replace_draft_appointment_letter_pdf",
    "snapshot_approved_template",
    "store_appointment_letter_pdf",
    "submit_previewed_draft",
]
