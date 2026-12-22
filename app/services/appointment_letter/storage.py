"""Private encrypted storage for draft Appointment Letter PDFs."""

import hashlib
import hmac
import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core import tenancy
from app.core.config import settings
from app.core.crypto import EncryptionKeyError, decrypt_bytes, encrypt_bytes
from app.models.appointment_letter import (
    LETTER_DRAFT,
    SOURCE_TEMPLATE,
    AppointmentLetterVersion,
)

PDF_MIME_TYPE = "application/pdf"
ENCRYPTED_PREFIX = b"enc:v1:"
APPOINTMENT_LETTER_STORAGE_DIR = (
    Path(__file__).resolve().parents[3] / "generated_files" / "appointment_letters"
)
_STORAGE_KEY_PATTERN = re.compile(
    r"(?P<version_id>[1-9][0-9]*)/(?P<file_name>[a-f0-9]{32}\.pdf\.enc)\Z"
)
_FILENAME_PATTERN = re.compile(r"[^A-Za-z0-9._-]+")


class AppointmentLetterStorageError(RuntimeError):
    """Raised when an appointment-letter PDF cannot be safely stored or read."""


def storage_root() -> Path:
    """Version ids restart at 1 in every customer database, so in multi mode
    each customer has its own folder; one customer's files are never read,
    overwritten or reconciled from another customer's context."""
    configured = settings.APPOINTMENT_LETTER_PRIVATE_ROOT.strip()
    base = Path(configured) if configured else APPOINTMENT_LETTER_STORAGE_DIR
    if tenancy.is_multi_tenant():
        base = base / "customers" / tenancy.require_tenant().slug
    return base


def snapshot_checksum(version: AppointmentLetterVersion) -> str:
    """Hash the exact JSON-compatible inputs associated with a draft PDF."""
    data = {
        "source_type": version.source_type,
        "template_id": version.template_id,
        "template_version_number": version.template_version_number,
        "template_content_sha256": version.template_content_sha256,
        "template_content_snapshot": version.template_content_snapshot,
        "employee": version.employee_details_snapshot,
        "compensation": version.compensation_snapshot,
        "terms": version.employment_terms_snapshot,
    }
    try:
        encoded = json.dumps(
            data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise AppointmentLetterStorageError(
            "Appointment Letter snapshots must contain valid JSON values."
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def lock_draft_version(db: Session, version_id: int) -> AppointmentLetterVersion:
    """Flush pending work and lock a freshly loaded draft until transaction end."""
    db.flush()
    version = (
        db.query(AppointmentLetterVersion)
        .filter(AppointmentLetterVersion.id == version_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if version is None:
        raise AppointmentLetterStorageError("Appointment Letter version not found.")
    if version.status != LETTER_DRAFT:
        raise AppointmentLetterStorageError("Only a draft version can be changed.")
    return version


def _safe_pdf_filename(filename: str) -> str:
    if not isinstance(filename, str) or not filename or "/" in filename or "\\" in filename:
        raise AppointmentLetterStorageError("A plain PDF filename is required.")
    if any(ord(character) < 32 for character in filename):
        raise AppointmentLetterStorageError("The PDF filename contains control characters.")

    safe_name = _FILENAME_PATTERN.sub("_", filename.strip())
    if (
        not safe_name
        or safe_name in {".", ".."}
        or not safe_name.lower().endswith(".pdf")
        or len(safe_name) > 255
    ):
        raise AppointmentLetterStorageError("The PDF filename is invalid.")
    return safe_name


def _storage_path(version_id: int, storage_key: str) -> Path:
    match = _STORAGE_KEY_PATTERN.fullmatch(storage_key)
    if match is None or int(match.group("version_id")) != version_id:
        raise AppointmentLetterStorageError("The appointment-letter storage key is invalid.")

    root = storage_root().resolve()
    version_dir = (root / str(version_id)).resolve()
    if version_dir.parent != root or version_dir.name != str(version_id):
        raise AppointmentLetterStorageError("The storage path is outside its version directory.")

    file_name = match.group("file_name")
    file_path = (version_dir / file_name).resolve()
    if file_path.parent != version_dir or file_path.name != file_name:
        raise AppointmentLetterStorageError("The storage path is outside its version directory.")
    return file_path


def _write_encrypted_file(path: Path, pdf_bytes: bytes) -> None:
    try:
        encrypted = encrypt_bytes(pdf_bytes)
    except EncryptionKeyError as exc:
        raise AppointmentLetterStorageError(
            "Appointment Letter file encryption is unavailable."
        ) from exc

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    temporary_path = path.with_name(f".{uuid4().hex}.tmp.enc")
    try:
        descriptor = os.open(str(temporary_path), flags, 0o600)
    except FileExistsError as exc:
        raise AppointmentLetterStorageError(
            "The temporary appointment-letter storage path already exists."
        ) from exc
    except OSError as exc:
        raise AppointmentLetterStorageError(
            "The appointment-letter PDF could not be staged."
        ) from exc

    try:
        with os.fdopen(descriptor, "wb") as stored_file:
            stored_file.write(encrypted)
            stored_file.flush()
            os.fsync(stored_file.fileno())
    except OSError as exc:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            raise AppointmentLetterStorageError(
                "The PDF staging failed and its temporary file could not be removed."
            ) from cleanup_error
        raise AppointmentLetterStorageError(
            "The appointment-letter PDF could not be staged."
        ) from exc

    reserved = False
    try:
        descriptor = os.open(str(path), flags, 0o600)
        reserved = True
        os.close(descriptor)
        os.replace(str(temporary_path), str(path))
        reserved = False
    except FileExistsError as exc:
        raise AppointmentLetterStorageError(
            "The unique appointment-letter storage path already exists."
        ) from exc
    except OSError as exc:
        raise AppointmentLetterStorageError(
            "The staged appointment-letter PDF could not be atomically stored."
        ) from exc
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            if reserved:
                try:
                    path.unlink()
                except OSError:
                    pass
            raise AppointmentLetterStorageError(
                "The appointment-letter temporary file could not be cleaned up."
            )
        if reserved:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_error:
                raise AppointmentLetterStorageError(
                    "The failed atomic PDF write left an incomplete file."
                ) from cleanup_error


def _prepare_storage_directory(version_id: int) -> None:
    try:
        root = storage_root()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        version_directory = root / str(version_id)
        version_directory.mkdir(mode=0o700, exist_ok=True)
        if os.name != "nt":
            os.chmod(root, 0o700)
            os.chmod(version_directory, 0o700)
    except OSError as exc:
        raise AppointmentLetterStorageError(
            "The private Appointment Letter storage directory is unavailable."
        ) from exc


def _write_and_attach(
    db: Session,
    version: AppointmentLetterVersion,
    pdf_bytes: bytes,
    safe_name: str,
) -> AppointmentLetterVersion:
    binding = snapshot_checksum(version)
    storage_key = f"{version.id}/{uuid4().hex}.pdf.enc"
    _prepare_storage_directory(version.id)
    path = _storage_path(version.id, storage_key)
    _write_encrypted_file(path, pdf_bytes)

    fields = (
        "pdf_storage_key",
        "pdf_filename",
        "pdf_mime_type",
        "pdf_size_bytes",
        "pdf_sha256",
        "pdf_snapshot_sha256",
    )
    original_metadata = {field: getattr(version, field) for field in fields}
    version.pdf_storage_key = storage_key
    version.pdf_filename = safe_name
    version.pdf_mime_type = PDF_MIME_TYPE
    version.pdf_size_bytes = len(pdf_bytes)
    version.pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    version.pdf_snapshot_sha256 = binding
    try:
        db.flush()
    except SQLAlchemyError as exc:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            raise AppointmentLetterStorageError(
                "PDF metadata could not be saved and the new file could not be removed."
            ) from cleanup_error
        for field, value in original_metadata.items():
            setattr(version, field, value)
        raise AppointmentLetterStorageError(
            "Appointment Letter PDF metadata could not be saved."
        ) from exc
    return version


def store_appointment_letter_pdf(
    db: Session,
    version_id: int,
    pdf_bytes: bytes,
    filename: str,
) -> AppointmentLetterVersion:
    """Encrypt and attach the first PDF to an existing DRAFT version.

    Metadata is flushed but not committed; the caller owns the database
    transaction. Use the explicit replacement operation to revise a draft.
    """
    if not isinstance(pdf_bytes, bytes) or not pdf_bytes.startswith(b"%PDF-"):
        raise AppointmentLetterStorageError("The content is not a valid PDF.")
    safe_name = _safe_pdf_filename(filename)

    version = lock_draft_version(db, version_id)
    if version.source_type == SOURCE_TEMPLATE:
        raise AppointmentLetterStorageError(
            "Template-based PDFs must be generated from the approved snapshot."
        )
    if any(
        getattr(version, field) is not None
        for field in (
            "pdf_storage_key",
            "pdf_filename",
            "pdf_mime_type",
            "pdf_size_bytes",
            "pdf_sha256",
        )
    ):
        raise AppointmentLetterStorageError(
            "A PDF is already attached to this version and cannot be overwritten."
        )

    return _write_and_attach(db, version, pdf_bytes, safe_name)


def replace_draft_appointment_letter_pdf(
    db: Session,
    version_id: int,
    pdf_bytes: bytes,
    filename: str,
) -> AppointmentLetterVersion:
    """Atomically stage a new encrypted PDF for a DRAFT version.

    The new file gets a unique key; the old file remains available if the
    surrounding database transaction rolls back. Unreferenced old files must
    be removed only by a later, transaction-aware orphan cleanup process.
    """
    if not isinstance(pdf_bytes, bytes) or not pdf_bytes.startswith(b"%PDF-"):
        raise AppointmentLetterStorageError("The content is not a valid PDF.")
    safe_name = _safe_pdf_filename(filename)

    version = lock_draft_version(db, version_id)
    if version.source_type == SOURCE_TEMPLATE:
        raise AppointmentLetterStorageError(
            "Template-based PDFs must be generated from the approved snapshot."
        )

    fields = (
        "pdf_storage_key",
        "pdf_filename",
        "pdf_mime_type",
        "pdf_size_bytes",
        "pdf_sha256",
    )
    metadata_values = [getattr(version, field) for field in fields]
    if any(value is None for value in metadata_values):
        raise AppointmentLetterStorageError(
            "A complete existing PDF is required before it can be replaced."
        )
    _storage_path(version.id, version.pdf_storage_key)
    return _write_and_attach(db, version, pdf_bytes, safe_name)


def read_appointment_letter_pdf(db: Session, version: AppointmentLetterVersion) -> bytes:
    """Authorize first; lock and recheck metadata before reading the entire PDF.

    On PostgreSQL the lock protects readers from replacement and reconciliation
    until transaction end. A stale version is rejected rather than reading an
    old file. The caller owns the session and must finish its transaction.
    """
    if version.id is None or not version.pdf_storage_key:
        raise AppointmentLetterStorageError("No stored PDF is associated with this version.")
    if (
        version.pdf_filename is None
        or version.pdf_mime_type != PDF_MIME_TYPE
        or not isinstance(version.pdf_size_bytes, int)
        or version.pdf_size_bytes <= 0
        or not isinstance(version.pdf_sha256, str)
        or re.fullmatch(r"[a-f0-9]{64}", version.pdf_sha256) is None
    ):
        raise AppointmentLetterStorageError("Appointment Letter PDF metadata is invalid.")
    if _safe_pdf_filename(version.pdf_filename) != version.pdf_filename:
        raise AppointmentLetterStorageError("Appointment Letter PDF filename is invalid.")

    path = _storage_path(version.id, version.pdf_storage_key)
    with db.no_autoflush:
        current = db.execute(
            select(
                AppointmentLetterVersion.pdf_storage_key,
                AppointmentLetterVersion.pdf_filename,
                AppointmentLetterVersion.pdf_mime_type,
                AppointmentLetterVersion.pdf_size_bytes,
                AppointmentLetterVersion.pdf_sha256,
                AppointmentLetterVersion.status,
                AppointmentLetterVersion.pdf_snapshot_sha256,
            )
            .where(AppointmentLetterVersion.id == version.id)
            .with_for_update()
        ).one_or_none()
    if current is None or tuple(current[:5]) != (
        version.pdf_storage_key,
        version.pdf_filename,
        version.pdf_mime_type,
        version.pdf_size_bytes,
        version.pdf_sha256,
    ):
        raise AppointmentLetterStorageError(
            "The stored PDF changed; reload the version before reading."
        )
    if current.status != LETTER_DRAFT and (
        not isinstance(current.pdf_snapshot_sha256, str)
        or not hmac.compare_digest(current.pdf_snapshot_sha256, snapshot_checksum(version))
    ):
        raise AppointmentLetterStorageError(
            "The submitted PDF has no valid snapshot binding and is quarantined."
        )
    if not path.is_file():
        raise AppointmentLetterStorageError("The stored Appointment Letter PDF is missing.")
    try:
        encrypted = path.read_bytes()
    except OSError as exc:
        raise AppointmentLetterStorageError(
            "The stored Appointment Letter PDF could not be read."
        ) from exc
    if not encrypted.startswith(ENCRYPTED_PREFIX):
        raise AppointmentLetterStorageError("The stored PDF is not encrypted.")
    try:
        pdf_bytes = decrypt_bytes(encrypted)
    except EncryptionKeyError as exc:
        raise AppointmentLetterStorageError(
            "The stored Appointment Letter PDF could not be decrypted."
        ) from exc

    if not pdf_bytes.startswith(b"%PDF-"):
        raise AppointmentLetterStorageError("The decrypted file is not a valid PDF.")
    if len(pdf_bytes) != version.pdf_size_bytes:
        raise AppointmentLetterStorageError("The stored Appointment Letter PDF size does not match.")
    checksum = hashlib.sha256(pdf_bytes).hexdigest()
    if not hmac.compare_digest(checksum, version.pdf_sha256):
        raise AppointmentLetterStorageError(
            "The stored Appointment Letter PDF checksum does not match."
        )
    return pdf_bytes


def reconcile_appointment_letter_orphans(db: Session) -> int:
    """Delete old unreferenced files for existing versions under PostgreSQL row locks.

    Run with a dedicated clean session and commit or roll back promptly. All
    PDF readers must use read_appointment_letter_pdf and its row lock. Files in
    directories with no committed version are deliberately left untouched.
    """
    if db.get_bind().dialect.name != "postgresql":
        raise AppointmentLetterStorageError(
            "Orphan reconciliation requires PostgreSQL row locks."
        )
    if db.new or db.dirty or db.deleted:
        raise AppointmentLetterStorageError(
            "Orphan reconciliation requires a clean dedicated session."
        )
    root = storage_root().resolve()
    if not root.exists():
        return 0
    cutoff = time.time() - 24 * 60 * 60
    removed = 0
    try:
        for directory in root.iterdir():
            if (
                directory.is_symlink()
                or not directory.is_dir()
                or re.fullmatch(r"[1-9][0-9]*", directory.name) is None
            ):
                continue
            version_id = int(directory.name)
            for candidate in directory.iterdir():
                key = f"{version_id}/{candidate.name}"
                if (
                    _STORAGE_KEY_PATTERN.fullmatch(key) is None
                    or candidate.is_symlink()
                    or not candidate.is_file()
                    or candidate.stat().st_mtime > cutoff
                ):
                    continue
                version = (
                    db.query(AppointmentLetterVersion)
                    .filter(AppointmentLetterVersion.id == version_id)
                    .populate_existing()
                    .with_for_update()
                    .one_or_none()
                )
                if version is None or version.pdf_storage_key == key:
                    continue
                path = _storage_path(version_id, key)
                if path != candidate or path.is_symlink():
                    raise AppointmentLetterStorageError("Unsafe orphan storage path.")
                path.unlink()
                removed += 1
    except OSError as exc:
        raise AppointmentLetterStorageError(
            "Appointment Letter orphan reconciliation failed."
        ) from exc
    return removed
