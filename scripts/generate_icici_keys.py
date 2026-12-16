"""Makes our key pair for the ICICI API encryption (see docs/icici/onboarding.md):

    staunch_icici_private.key   4096-bit RSA private key. Stays on the server,
                                never sent to anyone. ICICI_CLIENT_PRIVATE_KEY_PATH.
    staunch_icici.cer           self-signed certificate holding the public key
                                (PEM). This is what ICICI gets.
    staunch_icici.csr           certificate signing request, only if ICICI wants
                                a CA-signed certificate instead: give it to the CA.

    .venv/Scripts/python.exe scripts/generate_icici_keys.py --out C:\\Staunch\\icici_keys
        [--common-name hr.staunchtec.com] [--days 730]

Refuses to write inside the repository or over existing files.
"""
import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

REPO = Path(__file__).resolve().parents[2]
NAMES = ("staunch_icici_private.key", "staunch_icici.cer", "staunch_icici.csr")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate the 4096-bit key pair for ICICI.")
    parser.add_argument("--out", required=True, help="Folder outside the repository")
    parser.add_argument("--common-name", default="hr.staunchtec.com")
    parser.add_argument("--organization", default="Staunch Software")
    parser.add_argument("--days", type=int, default=730)
    args = parser.parse_args()

    out = Path(args.out).resolve()
    if out == REPO or REPO in out.parents:
        print(f"Refusing to write a private key inside the repository ({REPO}).")
        return 2
    existing = [n for n in NAMES if (out / n).exists()]
    if existing:
        print(f"Already there, not overwritten: {', '.join(existing)}. Use another folder.")
        return 2
    out.mkdir(parents=True, exist_ok=True)

    key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "IN"),
        x509.NameAttribute(NameOID.STATE_OR_PROVINCE_NAME, "Tamil Nadu"),
        x509.NameAttribute(NameOID.LOCALITY_NAME, "Chennai"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, args.organization),
        x509.NameAttribute(NameOID.COMMON_NAME, args.common_name),
    ])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=args.days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    csr = (
        x509.CertificateSigningRequestBuilder().subject_name(subject)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(args.common_name)]), critical=False)
        .sign(key, hashes.SHA256())
    )

    (out / NAMES[0]).write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    (out / NAMES[1]).write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    (out / NAMES[2]).write_bytes(csr.public_bytes(serialization.Encoding.PEM))

    fingerprint = certificate.fingerprint(hashes.SHA256()).hex(":").upper()
    print(f"Private key (keep secret): {out / NAMES[0]}")
    print(f"Certificate for ICICI:     {out / NAMES[1]}")
    print(f"CSR (only for a CA):       {out / NAMES[2]}")
    print(f"RSA {key.key_size} bits, valid until {certificate.not_valid_after_utc:%d-%m-%Y}")
    print(f"SHA-256 fingerprint: {fingerprint}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
