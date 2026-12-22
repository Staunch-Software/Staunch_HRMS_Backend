"""Validation of the supporting document uploaded with a bank change request:
allowed types, size limit, and a check that the content really is what the
extension claims."""
import re
from dataclasses import dataclass
from typing import Optional

from fastapi import UploadFile

MAX_BYTES = 5 * 1024 * 1024
CHUNK = 64 * 1024

# extension -> (content type, magic-number prefix)
ALLOWED = {
    "pdf": ("application/pdf", b"%PDF-"),
    "jpg": ("image/jpeg", b"\xff\xd8\xff"),
    "jpeg": ("image/jpeg", b"\xff\xd8\xff"),
    "png": ("image/png", b"\x89PNG\r\n\x1a\n"),
}
TYPES_TEXT = "PDF, JPG or PNG"


class UploadError(ValueError):
    pass


@dataclass
class ProofFile:
    name: str
    content_type: str
    data: bytes


def safe_name(filename: str) -> str:
    base = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip(" .")
    return base[:150] or "document"


async def read_proof(upload: Optional[UploadFile]) -> ProofFile:
    if upload is None or not (upload.filename or "").strip():
        raise UploadError("Upload a cancelled cheque, bank passbook or bank statement.")
    name = safe_name(upload.filename)
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension not in ALLOWED:
        raise UploadError(f"Only {TYPES_TEXT} files are allowed.")
    content_type, magic = ALLOWED[extension]
    chunks, total = [], 0
    while True:
        chunk = await upload.read(CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_BYTES:
            raise UploadError(f"The document must be {MAX_BYTES // (1024 * 1024)} MB or smaller.")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise UploadError("The uploaded document is empty.")
    if not data.startswith(magic):
        raise UploadError(f"The file is not a valid {extension.upper()} document.")
    return ProofFile(name=name, content_type=content_type, data=data)
