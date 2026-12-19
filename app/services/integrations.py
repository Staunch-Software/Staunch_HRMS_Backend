"""Per-customer integrations: the overlay onto settings, and what the
Settings > Integrations page reads and writes."""
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.integration import AttendanceIntegration, BankIntegration, OutlookIntegration

BANK_FIELDS = {
    "ICICI_API_KEY": "api_key", "ICICI_CORP_ID": "corp_id", "ICICI_USER_ID": "user_id",
    "ICICI_AGGR_ID": "aggr_id", "ICICI_AGGR_NAME": "aggr_name", "ICICI_URN": "urn",
    "ICICI_RSA_PUBLIC_KEY_PEM": "bank_certificate_pem", "ICICI_RSA_PRIVATE_KEY_PEM": "client_private_key_pem",
    "ICICI_CALLBACK_TOKEN": "callback_token", "ICICI_CALLBACK_ALLOWED_IPS": "callback_allowed_ips",
}
ATTENDANCE_FIELDS = {"MATRIX_API_BASE_URL": "base_url", "MATRIX_API_USERNAME": "username",
                     "MATRIX_API_PASSWORD": "password"}
OUTLOOK_FIELDS = {"EMAIL_OAUTH_TENANT_ID": "directory_id", "EMAIL_OAUTH_CLIENT_ID": "client_id",
                  "EMAIL_OAUTH_CLIENT_SECRET": "client_secret"}


def _first(db: Session, model):
    return db.query(model).order_by(model.id).first()


def overlay(base: Settings, db: Optional[Session] = None) -> Settings:
    if db is None:
        from app.core.db import SessionLocal

        with SessionLocal() as own:
            return overlay(base, own)
    update: dict = {}
    bank = _first(db, BankIntegration)
    if bank is not None and bank.enabled:
        update.update({name: getattr(bank, attr) or "" for name, attr in BANK_FIELDS.items()})
        update["ICICI_BASE_URL"] = bank.base_url or base.ICICI_BASE_URL
        update["ICICI_ENCRYPTION_ENABLED"] = bool(bank.encryption_enabled)
        update["ICICI_BANK_CERT_PATH"] = ""
        update["ICICI_CLIENT_PRIVATE_KEY_PATH"] = ""
    attendance = _first(db, AttendanceIntegration)
    if attendance is not None and attendance.enabled:
        update.update({name: getattr(attendance, attr) or "" for name, attr in ATTENDANCE_FIELDS.items()})
        update["MATRIX_API_TIMEOUT_SECONDS"] = float(attendance.timeout_seconds or 30.0)
    outlook = _first(db, OutlookIntegration)
    if outlook is not None and outlook.enabled:
        update.update({name: getattr(outlook, attr) or "" for name, attr in OUTLOOK_FIELDS.items()})
        update["EMAIL_SMTP_AUTH_MODE"] = "OAUTH2"
    return base.model_copy(update=update) if update else base


def ensure(db: Session, model):
    row = _first(db, model)
    if row is None:
        row = model(enabled=False)
        db.add(row)
        db.flush()
    return row


def new_callback_token() -> str:
    return secrets.token_urlsafe(32)


@dataclass
class GeneratedKeys:
    private_key_pem: str
    certificate_pem: str
    fingerprint: str
    valid_until: datetime


def generate_client_keys(common_name: str, organization: str, days: int = 730) -> GeneratedKeys:
    """A 4096-bit RSA key pair with a self-signed certificate: the
    certificate goes to ICICI, the private key never leaves the database."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "IN"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization[:64] or "HRMS customer"),
        x509.NameAttribute(NameOID.COMMON_NAME, common_name[:64]),
    ])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                    serialization.NoEncryption()).decode("ascii")
    return GeneratedKeys(private_key_pem=private_pem,
                         certificate_pem=certificate.public_bytes(serialization.Encoding.PEM).decode("ascii"),
                         fingerprint=certificate.fingerprint(hashes.SHA256()).hex(":").upper(),
                         valid_until=certificate.not_valid_after_utc)


def normalize_bank_certificate(text: str) -> str:
    """Accepts ICICI's certificate as PEM text, or as base64 DER (a .cer
    file read as text); returns PEM. Raises ValueError when it is neither."""
    import base64

    text = (text or "").strip()
    if "-----BEGIN" in text:
        data = text.encode("ascii")
        try:
            x509.load_pem_x509_certificate(data)
            return text + "\n"
        except ValueError:
            serialization.load_pem_public_key(data)
            return text + "\n"
    try:
        certificate = x509.load_der_x509_certificate(base64.b64decode(text, validate=False))
    except Exception as exc:
        raise ValueError("Not a certificate: upload ICICI's .cer file (PEM or DER).") from exc
    return certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")


def certificate_summary(pem: Optional[str]) -> Optional[dict]:
    if not pem:
        return None
    try:
        certificate = x509.load_pem_x509_certificate(pem.encode("ascii"))
    except ValueError:
        return {"subject": "Public key", "valid_until": None, "fingerprint": None}
    return {"subject": certificate.subject.rfc4514_string(),
            "valid_until": certificate.not_valid_after_utc.isoformat(),
            "fingerprint": certificate.fingerprint(hashes.SHA256()).hex(":").upper()}
