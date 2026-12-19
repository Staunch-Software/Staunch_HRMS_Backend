"""Encrypted recruitment documents. Existing inline records remain readable."""
import hashlib
import logging
import os
from pathlib import Path
import re
import secrets
import time

from sqlalchemy import event, select

from app.core import tenancy
from app.core.config import settings
from app.core.crypto import decrypt_bytes, encrypt_bytes
from .common import require
from .records import Document


def directory(tenant_id):
    config = settings.RECRUITMENT_PRIVATE_ROOT
    require(config and Path(config).is_absolute(), "Private document storage is unavailable.", 503)
    root = Path(config).resolve()
    for index in (settings.RECRUITMENT_WEB_INDEX, settings.RECRUITMENT_CANDIDATE_WEB_INDEX):
        public = Path(index).resolve().parent
        require(root != public and public not in root.parents, "Private storage cannot be in the web root.", 503)
    # Company numbers restart at 1 in every customer database, so in multi
    # mode each customer has its own folder; one customer's cleanup must never
    # see (and delete) another customer's files.
    base = root / "customers" / tenancy.require_tenant().slug if tenancy.is_multi_tenant() else root
    folder = base / "recruitment" / str(int(tenant_id))
    require(folder.resolve() == folder, "Invalid private document directory.", 503)
    return folder


def remove(paths):
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).warning("Private document cleanup scheduled for retry")


def committed(db):
    if not db.in_nested_transaction():
        db.info.pop("rec_created", None)
        remove(db.info.pop("rec_deleted", ()))


def rolled_back(db):
    if not db.in_nested_transaction():
        db.info.pop("rec_deleted", None)
        remove(db.info.pop("rec_created", ()))


def cleanup(db, action, path):
    if not event.contains(db, "after_commit", committed):
        event.listen(db, "after_commit", committed)
        event.listen(db, "after_rollback", rolled_back)
    db.info.setdefault(action, []).append(path)


def store(db, record, raw):
    encrypted = encrypt_bytes(raw)
    if not settings.RECRUITMENT_PRIVATE_ROOT:
        record.content = encrypted
        return
    folder = directory(record.tenant_id)
    key = secrets.token_hex(32)
    target = folder / key
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600), "wb") as out:
            cleanup(db, "rec_created", target)
            out.write(encrypted)
            out.flush()
            os.fsync(out.fileno())
    except OSError:
        raise RuntimeError("Private document write unavailable") from None
    record.content, record.storage_key = b"", key


def path_for(record):
    require(re.fullmatch(r"[a-f0-9]{64}", record.storage_key), "Invalid private document key.", 503)
    path = directory(record.tenant_id) / record.storage_key
    require(not path.is_symlink(), "Invalid private document path.", 503)
    return path


def read(record):
    try:
        encrypted = path_for(record).read_bytes() if record.storage_key else record.content
        raw = decrypt_bytes(encrypted)
    except OSError:
        require(False, "Private document is temporarily unavailable.", 503)
    require(hashlib.sha256(raw).hexdigest() == record.digest, "Private document integrity check failed.", 503)
    return raw


def erase_documents(db, *criteria):
    for record in db.scalars(select(Document).where(*criteria).with_for_update()):
        if record.storage_key:
            cleanup(db, "rec_deleted", path_for(record))
        db.delete(record)


def reconcile(db, tenant_id):
    """Recover unreferenced ciphertext from interrupted writes or retention cleanup."""
    if not settings.RECRUITMENT_PRIVATE_ROOT:
        return
    folder = directory(tenant_id)
    if not folder.is_dir():
        return
    threshold = time.time() - 86400
    for path in folder.iterdir():
        if not re.fullmatch(r"[a-f0-9]{64}", path.name) or path.is_symlink() or not path.is_file():
            continue
        try:
            if path.stat().st_mtime >= threshold:
                continue
        except FileNotFoundError:
            continue
        if not db.scalar(select(Document.id).where(Document.tenant_id == tenant_id,
                                                   Document.storage_key == path.name)):
            remove([path])
