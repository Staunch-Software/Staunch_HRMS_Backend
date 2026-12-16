"""Key material for the ICICI encryption envelope: ICICI's certificate
(encrypts what we send) and our own private key (decrypts what ICICI sends,
responses and callbacks). Each comes from its *_PEM setting or, failing
that, from the file at its *_PATH setting."""
from pathlib import Path
from typing import Optional

from app.core.config import Settings


def _read(pem: str, path: str) -> Optional[bytes]:
    if pem and pem.strip():
        return pem.replace("\n", "\n").encode("utf-8")
    if path and path.strip():
        return Path(path.strip()).read_bytes()
    return None


def bank_certificate(settings: Settings) -> Optional[bytes]:
    return _read(settings.ICICI_RSA_PUBLIC_KEY_PEM, settings.ICICI_BANK_CERT_PATH)


def client_private_key(settings: Settings) -> Optional[bytes]:
    return _read(settings.ICICI_RSA_PRIVATE_KEY_PEM, settings.ICICI_CLIENT_PRIVATE_KEY_PATH)
