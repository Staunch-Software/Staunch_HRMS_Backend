import base64
import hmac
import hashlib
from xml.parsers import expat
from pydantic import BaseModel, Field
import io
import socket
import struct
import zipfile
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from . import storage

from .api import Access, Db
from .common import finish, keyed, log, now, owned, require, utc
from .records import Document, RateLimit

router = APIRouter()
PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TYPES = {PDF: "pdf", DOCX: "docx", "image/jpeg": "jpg", "image/png": "png"}

CLEAN, BLOCKED, QUARANTINE, UNSCANNED = "CLEAN", "BLOCKED", "QUARANTINE", "UNSCANNED"
# Returned by scan() when ClamAV cannot be reached; never stored.
UNAVAILABLE = "UNAVAILABLE"
# Files HR and the joining flow may open: scanned clean, or accepted without
# a scan under RECRUITMENT_SCAN_MODE=fallback.
READABLE = (CLEAN, UNSCANNED)


def readable(status) -> bool:
    return status in READABLE


def scan_fallback() -> bool:
    return (settings.RECRUITMENT_SCAN_MODE or "").strip().lower() == "fallback"


def limit(db, key, maximum, seconds):
    # Commit counters independently before doing any domain work.
    identity = keyed(key)
    for attempt in range(2):
        row = db.scalar(select(RateLimit).where(RateLimit.key == identity).with_for_update())
        if not row:
            row = RateLimit(key=identity, started=now(), count=0)
            db.add(row)
        if utc(row.started) + timedelta(seconds=seconds) <= now():
            row.started, row.count = now(), 0
        if row.count >= maximum:
            db.rollback()
            raise HTTPException(429, "Please wait before trying again.")
        row.count += 1
        try:
            db.commit()
            return
        except IntegrityError:
            db.rollback()
    raise HTTPException(429, "Please try again later.")


def allowed(db, key, maximum, seconds) -> bool:
    """Like limit(), but answers False instead of refusing the request."""
    identity = keyed(key)
    row = db.scalar(select(RateLimit).where(RateLimit.key == identity).with_for_update())
    if not row:
        row = RateLimit(key=identity, started=now(), count=0)
        db.add(row)
    if utc(row.started) + timedelta(seconds=seconds) <= now():
        row.started, row.count = now(), 0
    if row.count >= maximum:
        return False
    row.count += 1
    db.flush()
    return True


def archive_check(content, member):
    require(0 < len(content) <= 10 * 1024 * 1024, "Office files must be at most 10 MB.", 422)
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            require(member in archive.namelist() and len(archive.infolist()) < 1000
                    and sum(item.file_size for item in archive.infolist()) <= 40000000
                    and len(set(archive.namelist())) == len(archive.infolist())
                    and all(not item.flag_bits & 1 and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                            for item in archive.infolist())
                    and not any("vbaproject" in name.lower() for name in archive.namelist()),
                    "Unsupported or oversized Office file.", 422)
    except zipfile.BadZipFile:
        raise HTTPException(422, "Invalid Office file.") from None


def scan(content):
    """Only release content after clamd reports a clean INSTREAM result."""
    try:
        with socket.create_connection((settings.RECRUITMENT_CLAMD_HOST, settings.RECRUITMENT_CLAMD_PORT), 5) as sock:
            sock.sendall(b"zINSTREAM\0")
            for i in range(0, len(content), 65536):
                chunk = content[i:i + 65536]
                sock.sendall(struct.pack(">I", len(chunk)) + chunk)
            sock.sendall(bytes(4))
            # zINSTREAM uses a NUL terminator. Do not wait for the peer to close,
            # and never treat an incomplete response as clean.
            reply = bytearray()
            while len(reply) < 1024 and b"\0" not in reply:
                chunk = sock.recv(1024 - len(reply))
                if not chunk:
                    break
                reply.extend(chunk)
            if not reply.endswith(b"\0"):
                return "QUARANTINE"
            response = bytes(reply[:-1])
            if response == b"stream: OK":
                return "CLEAN"
            if response.endswith(b" FOUND"):
                return "BLOCKED"
    except OSError:
        return UNAVAILABLE
    return QUARANTINE


def scan_status(content, mime) -> str:
    """The status to store for new content. Without a reachable scanner,
    fallback mode accepts PDF and images as UNSCANNED and refuses Word files."""
    result = scan(content)
    if result != UNAVAILABLE:
        return result
    if not scan_fallback():
        return QUARANTINE
    require(mime != DOCX, "Word files cannot be accepted right now. Upload the document as a PDF.", 422)
    return UNSCANNED


def upload(db, file, tenant_id, field, *, submission_id=None, prejoin_id=None):
    from .common import company_config
    policy = company_config(db, tenant_id)
    maximum = (policy.document_mb if prejoin_id else policy.resume_mb) * 1024 * 1024
    content = file.file.read(maximum + 1)
    require(0 < len(content) <= maximum, "Empty file or file over the size limit.", 422)
    mime = file.content_type
    allowed = {PDF, "image/jpeg", "image/png"} if prejoin_id else {PDF, DOCX}
    require(mime in allowed, "Unsupported document type.", 422)
    if mime == DOCX:
        archive_check(content, "word/document.xml")
    else:
        signature = {PDF: b"%PDF-", "image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}[mime]
        require(content.startswith(signature), "File type does not match its contents.", 422)
    status = scan_status(content, mime)
    require(status != BLOCKED, "Security scanning blocked this file.", 422)
    record = Document(tenant_id=tenant_id, field=field, submission_id=submission_id, prejoin_id=prejoin_id,
                      mime=mime, digest=hashlib.sha256(content).hexdigest(),
                      status=status)
    storage.store(db, record, content)
    db.add(record)
    db.flush()
    return record


def file_read(row):
    return dict(id=row.id, field=row.field, status=row.status, type=TYPES[row.mime], scanned=row.status == CLEAN)


@router.get("/files/{file_id}")
def download(file_id: int, db: Db, access: Access):
    access.require_hr()
    row = owned(db, Document, access.tenant.id, file_id)
    require(readable(row.status), "This file has not cleared security scanning.")
    data = storage.read(row)
    log(db, row.tenant_id, access.user, "file", row.id, "DOWNLOAD")
    finish(db)
    return Response(data, media_type=row.mime, headers={"Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="document-{file_id}.{TYPES[row.mime]}"'})


class PreviewTicket(BaseModel):
    until: int
    signature: str = Field(pattern=r"^[a-f0-9]{64}$")


def safe_file(db, access, file_id):
    access.require_hr()
    doc = owned(db, Document, access.tenant.id, file_id)
    require(readable(doc.status), "This document has not cleared scanning.")
    return doc


def signature(doc, user, until):
    return keyed(f"preview:{doc.tenant_id}:{user.id}:{doc.id}:{doc.digest}:{until}")


@router.post("/files/{file_id}/ticket")
def ticket(file_id: int, db: Db, access: Access):
    doc = safe_file(db, access, file_id)
    until = int(now().timestamp()) + 90
    return dict(until=until, signature=signature(doc, access.user, until))


def word_text(content):
    # Extract plain body text only. Reject DTDs and never follow relationships.
    parser = expat.ParserCreate(namespace_separator=" ")
    parts = []
    reading = False
    size = 0

    def reject(*_):
        raise ValueError

    def start(name, _):
        nonlocal reading
        reading = name.split()[-1] == "t"

    def end(name):
        nonlocal reading
        reading = False
        if name.split()[-1] == "p":
            append("\n", True)

    def append(value, force=False):
        nonlocal size
        if (reading or force) and size < 100000:
            parts.append(value[:100000 - size])
            size += len(parts[-1])

    parser.StartDoctypeDeclHandler = reject
    parser.ExternalEntityRefHandler = reject
    parser.StartElementHandler, parser.EndElementHandler = start, end
    parser.CharacterDataHandler = append
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as doc, doc.open("word/document.xml") as body:
            parser.ParseFile(body)
    except (expat.ExpatError, ValueError, KeyError, OSError, RuntimeError, zipfile.BadZipFile):
        raise HTTPException(422, "This document cannot be previewed.") from None
    return "".join(parts).strip()


@router.post("/files/{file_id}/preview")
def preview(file_id: int, data: PreviewTicket, db: Db, access: Access):
    doc = safe_file(db, access, file_id)
    require(data.until > int(now().timestamp()) and hmac.compare_digest(
            data.signature, signature(doc, access.user, data.until)), "Preview expired. Request a fresh preview.", 403)
    content = storage.read(doc)
    result = (dict(text=word_text(content)) if doc.mime == DOCX else
              dict(mime=doc.mime, data=base64.b64encode(content).decode("ascii")))
    log(db, doc.tenant_id, access.user, "file", doc.id, "PREVIEW")
    finish(db)
    return result
