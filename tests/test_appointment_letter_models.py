from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy import inspect

from app.models import (
    AdminUser,
    AppointmentLetter,
    AppointmentLetterEvent,
    AppointmentLetterTemplate,
    AppointmentLetterVersion,
)
from app.models.appointment_letter import (
    LETTER_PENDING_MANAGER,
    SOURCE_TEMPLATE,
    SOURCE_UPLOAD,
    TEMPLATE_APPROVED,
)
from app.models.employee import Employee
from app.services.appointment_letter.version_service import (
    AppointmentLetterVersionError,
    create_draft_version,
)


def _letter(db_session):
    employee = Employee(employee_code="AL-001", first_name="Ari")
    db_session.add(employee)
    db_session.flush()
    letter = AppointmentLetter(employee_id=employee.id)
    db_session.add(letter)
    db_session.flush()
    return letter


def test_appointment_letter_tables_are_registered(db_session):
    tables = set(inspect(db_session.bind).get_table_names())
    assert {
        "appointment_letters",
        "appointment_letter_versions",
        "appointment_letter_templates",
        "appointment_letter_events",
    } <= tables


def test_letter_version_number_is_unique_per_letter(db_session):
    letter = _letter(db_session)
    db_session.add(
        AppointmentLetterVersion(letter_id=letter.id, version_number=1, source_type=SOURCE_UPLOAD)
    )
    db_session.flush()
    db_session.add(
        AppointmentLetterVersion(letter_id=letter.id, version_number=1, source_type=SOURCE_UPLOAD)
    )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_pending_manager_version_requires_submission_data(db_session):
    letter = _letter(db_session)
    db_session.add(
        AppointmentLetterVersion(
            letter_id=letter.id,
            version_number=1,
            status=LETTER_PENDING_MANAGER,
            source_type=SOURCE_UPLOAD,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_template_version_requires_its_content_snapshot(db_session):
    letter = _letter(db_session)
    template = AppointmentLetterTemplate(
        template_code="STANDARD",
        name="Standard",
        version_number=1,
        content="<p>Appointment letter</p>",
        content_sha256="a" * 64,
    )
    db_session.add(template)
    db_session.flush()
    db_session.add(
        AppointmentLetterVersion(
            letter_id=letter.id,
            version_number=1,
            source_type=SOURCE_TEMPLATE,
            template_id=template.id,
            template_version_number=template.version_number,
            template_content_sha256=template.content_sha256,
            employee_details_snapshot={},
            compensation_snapshot={},
            employment_terms_snapshot={},
        )
    )

    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize(
    ("approved_by_username", "approved_at"),
    [
        ("template-approver", None),
        (None, datetime(2026, 1, 1, tzinfo=timezone.utc)),
    ],
)
def test_approved_template_requires_approver_snapshot_and_timestamp(
    db_session, approved_by_username, approved_at
):
    approver = AdminUser(username="template-approver", hashed_password="test-hash")
    db_session.add(approver)
    db_session.flush()
    db_session.add(
        AppointmentLetterTemplate(
            template_code="STANDARD",
            name="Standard",
            version_number=1,
            content="<p>Appointment letter</p>",
            content_sha256="a" * 64,
            status=TEMPLATE_APPROVED,
            approved_by_user_id=approver.id,
            approved_by_username=approved_by_username,
            approved_at=approved_at,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_rejected_version_requires_manager_action_timestamp(db_session):
    letter = _letter(db_session)
    db_session.add(
        AppointmentLetterVersion(
            letter_id=letter.id,
            version_number=1,
            status="REJECTED",
            source_type=SOURCE_UPLOAD,
            assigned_manager_employee_id=letter.employee_id,
            submitted_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            pdf_storage_key="private/appointment-letter.pdf",
            pdf_filename="appointment-letter.pdf",
            pdf_mime_type="application/pdf",
            pdf_size_bytes=1,
            pdf_sha256="a" * 64,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_event_with_actor_requires_username_snapshot(db_session):
    letter = _letter(db_session)
    actor = AdminUser(username="event-actor", hashed_password="test-hash")
    db_session.add(actor)
    db_session.flush()
    version = AppointmentLetterVersion(
        letter_id=letter.id,
        version_number=1,
        source_type=SOURCE_UPLOAD,
    )
    db_session.add(version)
    db_session.flush()
    db_session.add(
        AppointmentLetterEvent(
            version_id=version.id,
            actor_user_id=actor.id,
            action="SUBMITTED",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_event_idempotency_key_is_unique(db_session):
    letter = _letter(db_session)
    version = AppointmentLetterVersion(
        letter_id=letter.id,
        version_number=1,
        source_type=SOURCE_UPLOAD,
    )
    db_session.add(version)
    db_session.flush()
    db_session.add(
        AppointmentLetterEvent(
            version_id=version.id,
            action="SUBMITTED",
            idempotency_key="letter-version-1-submit",
        )
    )
    db_session.flush()
    db_session.add(
        AppointmentLetterEvent(
            version_id=version.id,
            action="SUBMITTED",
            idempotency_key="letter-version-1-submit",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_creator_snapshot_is_captured_and_cannot_be_changed(db_session):
    letter = _letter(db_session)
    creator = AdminUser(username="original-creator", hashed_password="test-hash")
    db_session.add(creator)
    db_session.flush()
    version = AppointmentLetterVersion(
        letter_id=letter.id, version_number=1, source_type=SOURCE_UPLOAD,
        created_by_user_id=creator.id,
    )
    db_session.add(version)
    db_session.flush()
    assert version.created_by_name_snapshot == "original-creator"
    creator.username = "renamed-creator"
    db_session.flush()
    assert version.created_by_name_snapshot == "original-creator"
    version.created_by_name_snapshot = "forged"
    with pytest.raises(ValueError, match="immutable"):
        db_session.flush()


def test_creator_snapshot_rejects_forged_initial_name(db_session):
    letter = _letter(db_session)
    creator = AdminUser(username="actual-creator", hashed_password="test-hash")
    db_session.add(creator)
    db_session.flush()
    db_session.add(AppointmentLetterVersion(
        letter_id=letter.id, version_number=1, source_type=SOURCE_UPLOAD,
        created_by_user_id=creator.id, created_by_name_snapshot="someone-else",
    ))
    with pytest.raises(ValueError, match="does not match"):
        db_session.flush()


def test_creator_cannot_be_removed_by_direct_update(db_session):
    letter = _letter(db_session)
    creator = AdminUser(username="retained-creator", hashed_password="test-hash")
    db_session.add(creator)
    db_session.flush()
    version = AppointmentLetterVersion(
        letter_id=letter.id, version_number=1, source_type=SOURCE_UPLOAD,
        created_by_user_id=creator.id,
    )
    db_session.add(version)
    db_session.flush()
    version.created_by_user_id = None
    with pytest.raises(ValueError, match="cannot be changed directly"):
        db_session.flush()


def test_creator_deletion_keeps_snapshot_in_sqlite(db_session):
    db_session.connection().exec_driver_sql("PRAGMA foreign_keys=ON")
    try:
        letter = _letter(db_session)
        creator = AdminUser(username="deleted-creator", hashed_password="test-hash")
        db_session.add(creator)
        db_session.flush()
        version = AppointmentLetterVersion(
            letter_id=letter.id, version_number=1, source_type=SOURCE_UPLOAD,
            created_by_user_id=creator.id, status="DRAFT",
            pdf_storage_key="1/example.pdf.enc", pdf_filename="letter.pdf",
            pdf_mime_type="application/pdf", pdf_size_bytes=5, pdf_sha256="a" * 64,
        )
        db_session.add(version)
        db_session.flush()
        version.status = "PENDING_MANAGER"
        version.assigned_manager_employee_id = letter.employee_id
        version.submitted_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        db_session.flush()
        db_session.delete(creator)
        db_session.flush()
        db_session.expire(version)
        assert version.created_by_user_id is None
        assert version.created_by_name_snapshot == "deleted-creator"
    finally:
        db_session.rollback()
        db_session.connection().exec_driver_sql("PRAGMA foreign_keys=OFF")


def _rejected_version(db_session, letter, actor):
    version = AppointmentLetterVersion(
        letter_id=letter.id, version_number=1, source_type=SOURCE_UPLOAD,
        status="DRAFT", pdf_storage_key="1/example.pdf.enc", pdf_filename="letter.pdf",
        pdf_mime_type="application/pdf", pdf_size_bytes=5, pdf_sha256="a" * 64,
        pdf_snapshot_sha256="b" * 64,
    )
    db_session.add(version)
    db_session.flush()
    version.status = "PENDING_MANAGER"
    version.assigned_manager_employee_id = letter.employee_id
    version.submitted_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    db_session.flush()
    version.status = "REJECTED"
    version.manager_action_by_user_id = actor.id
    version.manager_action_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    db_session.flush()
    return version


def test_correction_accepts_rejected_predecessor_and_increasing_number(db_session):
    letter = _letter(db_session)
    actor = AdminUser(username="correction-actor", hashed_password="test-hash")
    db_session.add(actor)
    db_session.flush()
    rejected = _rejected_version(db_session, letter, actor)
    correction = create_draft_version(db_session, AppointmentLetterVersion(
        letter_id=letter.id, version_number=2, source_type=SOURCE_UPLOAD,
        supersedes_version_id=rejected.id,
    ))
    assert correction.supersedes_version_id == rejected.id


@pytest.mark.parametrize(
    "reason", ["wrong-letter", "not-rejected", "missing", "not-increasing", "self"]
)
def test_invalid_correction_is_rejected_by_service(db_session, reason):
    letter = _letter(db_session)
    actor = AdminUser(username="correction-actor", hashed_password="test-hash")
    db_session.add(actor)
    db_session.flush()
    predecessor = _rejected_version(db_session, letter, actor)
    target_letter_id = letter.id
    predecessor_id = predecessor.id
    number = 2
    if reason == "wrong-letter":
        employee = Employee(employee_code="AL-002", first_name="Other")
        db_session.add(employee)
        db_session.flush()
        other = AppointmentLetter(employee_id=employee.id)
        db_session.add(other)
        db_session.flush()
        target_letter_id = other.id
    elif reason == "not-rejected":
        predecessor = create_draft_version(db_session, AppointmentLetterVersion(
            letter_id=letter.id, version_number=2, source_type=SOURCE_UPLOAD,
            supersedes_version_id=predecessor.id,
        ))
        predecessor_id = predecessor.id
        number = 3
    elif reason == "missing":
        predecessor_id = 9999
    elif reason == "self":
        predecessor_id = 9999
    else:
        number = 1
    with pytest.raises(AppointmentLetterVersionError):
        create_draft_version(db_session, AppointmentLetterVersion(
            id=9999 if reason == "self" else None,
            letter_id=target_letter_id, version_number=number, source_type=SOURCE_UPLOAD,
            supersedes_version_id=predecessor_id,
        ))


def test_new_version_must_exceed_all_existing_versions(db_session):
    letter = _letter(db_session)
    create_draft_version(db_session, AppointmentLetterVersion(
        letter_id=letter.id, version_number=3, source_type=SOURCE_UPLOAD,
    ))
    with pytest.raises(AppointmentLetterVersionError, match="strictly increasing"):
        create_draft_version(db_session, AppointmentLetterVersion(
            letter_id=letter.id, version_number=2, source_type=SOURCE_UPLOAD,
        ))


def test_correction_requires_and_cannot_clear_predecessor(db_session):
    letter = _letter(db_session)
    actor = AdminUser(username="lineage-actor", hashed_password="test-hash")
    db_session.add(actor)
    db_session.flush()
    rejected = _rejected_version(db_session, letter, actor)
    with pytest.raises(AppointmentLetterVersionError, match="must supersede"):
        create_draft_version(db_session, AppointmentLetterVersion(
            letter_id=letter.id, version_number=2, source_type=SOURCE_UPLOAD,
        ))
    correction = create_draft_version(db_session, AppointmentLetterVersion(
        letter_id=letter.id, version_number=2, source_type=SOURCE_UPLOAD,
        supersedes_version_id=rejected.id,
    ))
    correction.supersedes_version_id = None
    with pytest.raises(ValueError, match="cannot remove"):
        db_session.flush()


@pytest.mark.parametrize("missing", ["pdf_mime_type", "pdf_size_bytes"])
def test_attached_pdf_requires_mime_and_size(db_session, missing):
    letter = _letter(db_session)
    metadata = dict(
        pdf_storage_key="1/example.pdf.enc", pdf_filename="letter.pdf",
        pdf_mime_type="application/pdf", pdf_size_bytes=5, pdf_sha256="a" * 64,
    )
    metadata[missing] = None
    db_session.add(AppointmentLetterVersion(
        letter_id=letter.id, version_number=1, source_type=SOURCE_UPLOAD, **metadata
    ))
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize("stage", ["manager", "hr", "publisher"])
def test_decision_actor_snapshots_are_immutable(db_session, stage):
    letter = _letter(db_session)
    actor = AdminUser(username="decision-actor", hashed_password="test-hash")
    db_session.add(actor)
    db_session.flush()
    version = AppointmentLetterVersion(
        letter_id=letter.id, version_number=1, source_type=SOURCE_UPLOAD,
        status="DRAFT", pdf_storage_key="1/example.pdf.enc", pdf_filename="letter.pdf",
        pdf_mime_type="application/pdf", pdf_size_bytes=5, pdf_sha256="a" * 64,
        pdf_snapshot_sha256="b" * 64,
    )
    db_session.add(version)
    db_session.flush()
    version.status = "PENDING_MANAGER"
    version.assigned_manager_employee_id = letter.employee_id
    version.submitted_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    db_session.flush()
    version.status = "PENDING_HR"
    version.manager_action_by_user_id = actor.id
    version.manager_action_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    db_session.flush()
    field, name = "manager_action_by_user_id", "manager_action_by_name_snapshot"
    if stage in ("hr", "publisher"):
        version.status = "APPROVED"
        version.hr_action_by_user_id = actor.id
        version.hr_action_at = datetime(2026, 1, 3, tzinfo=timezone.utc)
        db_session.flush()
        field, name = "hr_action_by_user_id", "hr_action_by_name_snapshot"
    if stage == "publisher":
        version.status = "PUBLISHED"
        version.published_by_user_id = actor.id
        version.published_at = datetime(2026, 1, 4, tzinfo=timezone.utc)
        db_session.flush()
        field, name = "published_by_user_id", "published_by_name_snapshot"
    assert getattr(version, name) == "decision-actor"
    actor.username = "renamed-actor"
    db_session.flush()
    assert getattr(version, name) == "decision-actor"
    setattr(version, field, None)
    with pytest.raises(ValueError, match="cannot be changed directly"):
        db_session.flush()


def test_deleted_decision_actor_keeps_name_snapshot_in_sqlite(db_session):
    db_session.connection().exec_driver_sql("PRAGMA foreign_keys=ON")
    try:
        letter = _letter(db_session)
        actor = AdminUser(username="removed-manager", hashed_password="test-hash")
        db_session.add(actor)
        db_session.flush()
        version = _rejected_version(db_session, letter, actor)
        assert version.manager_action_by_name_snapshot == "removed-manager"
        db_session.delete(actor)
        db_session.flush()
        db_session.expire(version)
        assert version.manager_action_by_user_id is None
        assert version.manager_action_by_name_snapshot == "removed-manager"
    finally:
        db_session.rollback()
        db_session.connection().exec_driver_sql("PRAGMA foreign_keys=OFF")


def test_decision_actor_name_cannot_be_forged_after_action(db_session):
    letter = _letter(db_session)
    actor = AdminUser(username="real-manager", hashed_password="test-hash")
    db_session.add(actor)
    db_session.flush()
    version = _rejected_version(db_session, letter, actor)
    version.manager_action_by_name_snapshot = "forged-manager"
    with pytest.raises(ValueError, match="immutable"):
        db_session.flush()
