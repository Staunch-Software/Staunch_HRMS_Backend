from datetime import datetime, timedelta, timezone
import hashlib
import os
import time
from types import SimpleNamespace

import pytest
from jose import jwt
from sqlalchemy import update
from sqlalchemy.dialects import postgresql
from fastapi import HTTPException

from app.core.crypto import encrypt_bytes
from app.core.security import decode_token_claims
from app.models.appointment_letter import (
    LETTER_DRAFT,
    LETTER_PENDING_MANAGER,
    SOURCE_UPLOAD,
    AppointmentLetter,
    AppointmentLetterVersion,
)
from app.models.employee import Employee
from app.models.user import AdminUser
from app.services.appointment_letter import storage
from app.services.appointment_letter import preview as preview_service
from app.services.appointment_letter.preview import (
    preview_draft_pdf,
    submit_previewed_draft,
)
from app.services.appointment_letter.storage import (
    AppointmentLetterStorageError,
    read_appointment_letter_pdf,
    reconcile_appointment_letter_orphans,
    replace_draft_appointment_letter_pdf,
    store_appointment_letter_pdf,
)

PDF_BYTES = b"%PDF-1.7\nappointment letter test\n%%EOF"


def _draft_version(db_session):
    employee = Employee(employee_code="STORE-001", first_name="Storage")
    db_session.add(employee)
    db_session.flush()
    letter = AppointmentLetter(employee_id=employee.id)
    db_session.add(letter)
    db_session.flush()
    version = AppointmentLetterVersion(
        letter_id=letter.id,
        version_number=1,
        status=LETTER_DRAFT,
        source_type=SOURCE_UPLOAD,
        employee_details_snapshot={},
        compensation_snapshot={},
        employment_terms_snapshot={},
    )
    db_session.add(version)
    db_session.flush()
    return version, employee


def test_store_encrypts_pdf_and_persists_metadata(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)

    stored = store_appointment_letter_pdf(
        db_session, version.id, PDF_BYTES, "Appointment Letter.pdf"
    )
    db_session.commit()

    assert stored.pdf_storage_key.startswith(f"{version.id}/")
    assert stored.pdf_filename == "Appointment_Letter.pdf"
    assert stored.pdf_mime_type == "application/pdf"
    assert stored.pdf_size_bytes == len(PDF_BYTES)
    assert stored.pdf_sha256 == hashlib.sha256(PDF_BYTES).hexdigest()

    path = tmp_path / stored.pdf_storage_key
    encrypted_bytes = path.read_bytes()
    assert encrypted_bytes.startswith(b"enc:v1:")
    assert encrypted_bytes != PDF_BYTES
    assert read_appointment_letter_pdf(db_session, stored) == PDF_BYTES


def test_existing_pdf_cannot_be_overwritten(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    stored_path = tmp_path / version.pdf_storage_key
    original_file = stored_path.read_bytes()

    with pytest.raises(AppointmentLetterStorageError, match="cannot be overwritten"):
        store_appointment_letter_pdf(
            db_session, version.id, b"%PDF-1.7\nreplacement\n", "replacement.pdf"
        )

    assert stored_path.read_bytes() == original_file


def test_submitted_pdf_cannot_be_replaced(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, employee = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    stored_path = tmp_path / version.pdf_storage_key
    original_file = stored_path.read_bytes()
    version.status = LETTER_PENDING_MANAGER
    version.assigned_manager_employee_id = employee.id
    version.submitted_at = datetime.now(timezone.utc)
    db_session.commit()

    with pytest.raises(AppointmentLetterStorageError, match="Only a draft"):
        replace_draft_appointment_letter_pdf(
            db_session, version.id, b"%PDF-1.7\nreplacement\n", "replacement.pdf"
        )

    assert stored_path.read_bytes() == original_file
    assert read_appointment_letter_pdf(db_session, version) == PDF_BYTES


def test_draft_pdf_replacement_is_atomic_and_updates_metadata(
    db_session, monkeypatch, tmp_path
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    old_key = version.pdf_storage_key
    old_path = tmp_path / old_key
    old_encrypted_file = old_path.read_bytes()
    replacement_bytes = b"%PDF-1.7\nupdated draft preview\n%%EOF"

    replaced = replace_draft_appointment_letter_pdf(
        db_session, version.id, replacement_bytes, "updated-letter.pdf"
    )
    db_session.commit()

    assert replaced.pdf_storage_key != old_key
    assert replaced.pdf_filename == "updated-letter.pdf"
    assert replaced.pdf_size_bytes == len(replacement_bytes)
    assert replaced.pdf_sha256 == hashlib.sha256(replacement_bytes).hexdigest()
    assert read_appointment_letter_pdf(db_session, replaced) == replacement_bytes
    assert old_path.read_bytes() == old_encrypted_file
    assert not list((tmp_path / str(version.id)).glob("*.tmp.enc"))


def test_draft_pdf_replacement_requires_an_existing_pdf(
    db_session, monkeypatch, tmp_path
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)

    with pytest.raises(AppointmentLetterStorageError, match="complete existing PDF"):
        replace_draft_appointment_letter_pdf(
            db_session, version.id, b"%PDF-1.7\nreplacement\n", "replacement.pdf"
        )


@pytest.mark.parametrize("damage", ["missing", "checksum"])
def test_read_detects_missing_or_modified_files(
    db_session, monkeypatch, tmp_path, damage
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    stored_path = tmp_path / version.pdf_storage_key
    if damage == "missing":
        stored_path.unlink()
    else:
        stored_path.write_bytes(encrypt_bytes(b"%PDF-1.7\nmodified\n"))

    with pytest.raises(AppointmentLetterStorageError):
        read_appointment_letter_pdf(db_session, version)


def test_read_rejects_path_traversal(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    version.pdf_storage_key = f"../{version.id}/outside.pdf.enc"

    with pytest.raises(AppointmentLetterStorageError, match="storage key is invalid"):
        read_appointment_letter_pdf(db_session, version)


def test_submission_uses_exact_previewed_bytes(db_session, seeded_admin, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, employee = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    manager = Employee(employee_code="STORE-MANAGER", first_name="Manager")
    db_session.add(manager)
    db_session.flush()
    submitted = submit_previewed_draft(
        db_session, version.id, seeded_admin, manager.id, preview.token
    )
    db_session.commit()
    assert submitted.status == LETTER_PENDING_MANAGER
    assert read_appointment_letter_pdf(db_session, submitted) == preview.pdf_bytes == PDF_BYTES


def test_replacement_invalidates_previous_preview(db_session, seeded_admin, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, employee = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    replace_draft_appointment_letter_pdf(
        db_session, version.id, b"%PDF-1.7\nchanged\n", "letter.pdf"
    )
    db_session.commit()
    with pytest.raises(AppointmentLetterStorageError, match="stale"):
        submit_previewed_draft(
            db_session, version.id, seeded_admin, employee.id, preview.token
        )


@pytest.mark.parametrize("invalid", ["tampered", "different-actor", "expired", "revoked"])
def test_submission_requires_valid_actor_bound_preview_token(
    db_session, seeded_admin, monkeypatch, tmp_path, invalid
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, employee = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    actor = seeded_admin
    token = preview.token
    if invalid == "tampered":
        token += "x"
    elif invalid == "different-actor":
        actor = AdminUser(username="another-hr", hashed_password="test-hash", is_active=True)
        db_session.add(actor)
        db_session.flush()
    elif invalid == "expired":
        claims = preview_service._preview_claims(version, actor)
        claims["exp"] = datetime.now(timezone.utc) - timedelta(minutes=1)
        token = jwt.encode(claims, preview_service._preview_signing_key(), algorithm="HS256")
    else:
        actor.token_version += 1
    with pytest.raises(AppointmentLetterStorageError, match="preview"):
        submit_previewed_draft(db_session, version.id, actor, employee.id, token)
    assert version.status == LETTER_DRAFT


def test_preview_token_is_not_an_access_token(db_session, seeded_admin, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    with pytest.raises(HTTPException):
        decode_token_claims(preview.token)


@pytest.mark.parametrize("field,value", [
    ("version_number", 2),
    ("pdf_filename", "renamed.pdf"),
])
def test_preview_token_rejects_changed_version_metadata(
    db_session, seeded_admin, monkeypatch, tmp_path, field, value
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, employee = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    original_value = getattr(version, field)
    setattr(version, field, value)
    db_session.commit()
    setattr(version, field, original_value)
    db_session.commit()
    with pytest.raises(AppointmentLetterStorageError, match="stale"):
        submit_previewed_draft(db_session, version.id, seeded_admin, employee.id, preview.token)


@pytest.mark.parametrize("legacy_status", ["PENDING_MANAGER", "APPROVED"])
def test_legacy_submitted_pdf_without_binding_is_quarantined(
    db_session, seeded_admin, monkeypatch, tmp_path, legacy_status
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, employee = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    version.status = LETTER_PENDING_MANAGER
    version.assigned_manager_employee_id = employee.id
    version.submitted_at = datetime.now(timezone.utc)
    db_session.commit()
    fields = {"pdf_snapshot_sha256": None}
    if legacy_status == "APPROVED":
        fields.update(
            status="APPROVED", manager_action_at=datetime.now(timezone.utc),
            hr_action_at=datetime.now(timezone.utc),
        )
    db_session.execute(update(AppointmentLetterVersion)
                       .where(AppointmentLetterVersion.id == version.id).values(**fields))
    db_session.commit()
    with pytest.raises(AppointmentLetterStorageError, match="quarantined"):
        read_appointment_letter_pdf(db_session, version)
    if legacy_status == "APPROVED":
        version.status = "PUBLISHED"
        version.published_by_user_id = seeded_admin.id
        version.published_at = datetime.now(timezone.utc)
    else:
        version.status = "PENDING_HR"
        version.manager_action_by_user_id = seeded_admin.id
        version.manager_action_at = datetime.now(timezone.utc)
    with pytest.raises(ValueError, match="quarantined"):
        db_session.flush()


def test_unbound_legacy_pending_version_can_be_rejected(
    db_session, seeded_admin, monkeypatch, tmp_path
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, employee = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    version.status = LETTER_PENDING_MANAGER
    version.assigned_manager_employee_id = employee.id
    version.submitted_at = datetime.now(timezone.utc)
    db_session.commit()
    db_session.execute(update(AppointmentLetterVersion)
                       .where(AppointmentLetterVersion.id == version.id)
                       .values(pdf_snapshot_sha256=None))
    db_session.commit()
    version.status = "REJECTED"
    version.manager_action_by_user_id = seeded_admin.id
    version.manager_action_at = datetime.now(timezone.utc)
    db_session.flush()
    assert version.pdf_snapshot_sha256 is None


def test_submission_rechecks_stored_pdf_integrity(
    db_session, seeded_admin, monkeypatch, tmp_path
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, employee = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    (tmp_path / preview.storage_key).write_bytes(encrypt_bytes(b"%PDF-1.7\nchanged\n"))

    with pytest.raises(AppointmentLetterStorageError, match="does not match"):
        submit_previewed_draft(
            db_session, version.id, seeded_admin, employee.id, preview.token
        )
    assert version.status == LETTER_DRAFT


def test_preview_rejects_non_hr(db_session, seeded_admin, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    seeded_admin.role = "EMPLOYEE"
    with pytest.raises(AppointmentLetterStorageError, match="active HR"):
        preview_draft_pdf(db_session, version.id, seeded_admin)


@pytest.mark.parametrize(
    "field", ["employee_details_snapshot", "compensation_snapshot", "employment_terms_snapshot"]
)
def test_snapshot_change_invalidates_preview(
    db_session, seeded_admin, monkeypatch, tmp_path, field
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, employee = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    setattr(version, field, {"changed": "value"})
    db_session.commit()
    with pytest.raises(AppointmentLetterStorageError, match="snapshots changed"):
        submit_previewed_draft(
            db_session, version.id, seeded_admin, employee.id, preview.token
        )
    with pytest.raises(AppointmentLetterStorageError, match="stale"):
        preview_draft_pdf(db_session, version.id, seeded_admin)


def test_restoring_a_changed_snapshot_does_not_restore_old_preview(
    db_session, seeded_admin, monkeypatch, tmp_path
):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    version.employment_terms_snapshot = {"changed": True}
    db_session.commit()
    version.employment_terms_snapshot = {}
    db_session.commit()
    with pytest.raises(AppointmentLetterStorageError, match="stale"):
        preview_draft_pdf(db_session, version.id, seeded_admin)


def test_replacement_rollback_preserves_prior_file(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    old_key = version.pdf_storage_key
    replace_draft_appointment_letter_pdf(
        db_session, version.id, b"%PDF-1.7\nreplacement\n", "letter.pdf"
    )
    new_key = version.pdf_storage_key
    db_session.rollback()
    assert version.pdf_storage_key == old_key
    assert read_appointment_letter_pdf(db_session, version) == PDF_BYTES
    assert (tmp_path / new_key).exists()


def test_stale_reader_cannot_open_an_old_replaced_file(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    stale = AppointmentLetterVersion(
        id=version.id, pdf_storage_key=version.pdf_storage_key,
        pdf_filename=version.pdf_filename, pdf_mime_type=version.pdf_mime_type,
        pdf_size_bytes=version.pdf_size_bytes, pdf_sha256=version.pdf_sha256,
    )
    replace_draft_appointment_letter_pdf(
        db_session, version.id, b"%PDF-1.7\nnew\n", "new.pdf"
    )
    db_session.commit()
    with pytest.raises(AppointmentLetterStorageError, match="changed"):
        read_appointment_letter_pdf(db_session, stale)


def test_pdf_read_requests_row_lock_before_opening_file(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()
    original_execute = db_session.execute
    original_read = type(tmp_path).read_bytes
    queries = []

    def capture_execute(statement, *args, **kwargs):
        queries.append(str(statement.compile(dialect=postgresql.dialect())))
        return original_execute(statement, *args, **kwargs)

    def checked_read(path):
        assert any("FOR UPDATE" in sql for sql in queries)
        return original_read(path)

    monkeypatch.setattr(db_session, "execute", capture_execute)
    monkeypatch.setattr(type(tmp_path), "read_bytes", checked_read)
    assert read_appointment_letter_pdf(db_session, version) == PDF_BYTES


def test_replacement_failure_preserves_previous_pdf(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    version, _ = _draft_version(db_session)
    store_appointment_letter_pdf(db_session, version.id, PDF_BYTES, "letter.pdf")
    db_session.commit()

    def fail_replace(*args):
        raise OSError("simulated failure")

    monkeypatch.setattr(storage.os, "replace", fail_replace)
    with pytest.raises(AppointmentLetterStorageError, match="atomically stored"):
        replace_draft_appointment_letter_pdf(
            db_session, version.id, b"%PDF-1.7\nreplacement\n", "letter.pdf"
        )
    assert read_appointment_letter_pdf(db_session, version) == PDF_BYTES


def test_reconciliation_refuses_sqlite_without_row_locks(db_session):
    with pytest.raises(AppointmentLetterStorageError, match="PostgreSQL row locks"):
        reconcile_appointment_letter_orphans(db_session)


class _ReconciliationSession:
    new = ()
    dirty = ()
    deleted = ()

    def __init__(self, referenced_key):
        self.referenced_key = referenced_key

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    def query(self, model):
        return self

    def filter(self, *args):
        return self

    def populate_existing(self):
        return self

    def with_for_update(self):
        return self

    def one_or_none(self):
        return SimpleNamespace(pdf_storage_key=self.referenced_key)


def _orphan_files(tmp_path):
    directory = tmp_path / "1"
    directory.mkdir()
    referenced = directory / ("a" * 32 + ".pdf.enc")
    orphan = directory / ("b" * 32 + ".pdf.enc")
    for path in (referenced, orphan):
        path.write_bytes(b"enc:v1:test")
        age = time.time() - 90000
        os.utime(path, (age, age))
    return referenced, orphan


def test_reconciliation_preserves_referenced_file(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    referenced, orphan = _orphan_files(tmp_path)
    db = _ReconciliationSession(f"1/{referenced.name}")

    assert reconcile_appointment_letter_orphans(db) == 1
    assert referenced.exists()
    assert not orphan.exists()


def test_reconciliation_surfaces_cleanup_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    referenced, orphan = _orphan_files(tmp_path)
    db = _ReconciliationSession(f"1/{referenced.name}")
    original_unlink = type(orphan).unlink

    def fail_orphan(path, *args, **kwargs):
        if path == orphan:
            raise OSError("simulated cleanup failure")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(type(orphan), "unlink", fail_orphan)
    with pytest.raises(AppointmentLetterStorageError, match="reconciliation failed"):
        reconcile_appointment_letter_orphans(db)
    assert referenced.exists()
    assert orphan.exists()
