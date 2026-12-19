"""One-time copy of the integration settings in .env (ICICI, Matrix, Outlook
sign-in) into a customer's own database, as rows of Settings > Integrations.

For the original Staunch installation when it becomes a customer. After the
copy, the rows are used and the .env values are no longer needed for this
customer. Prints field names only, never values.

    python -m app.control.copy_env_integrations --customer staunch            # dry run
    python -m app.control.copy_env_integrations --customer staunch --apply \\
        --client-certificate ~/icici_keys/staunch_icici.cer

In single mode leave out --customer: the copy goes into the one database.
"""
import argparse
import hashlib
import sys
from pathlib import Path
from typing import Optional

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from app.core import tenancy
from app.core.config import Settings, settings
from app.models.integration import AttendanceIntegration, BankIntegration, OutlookIntegration
from app.services import integrations
from app.services.icici_api import keys

UPDATED_BY = "copied from .env"


def certificate_pem(data: bytes) -> str:
    """PEM text for a certificate or public key given as PEM or binary DER."""
    if b"-----BEGIN" in data:
        return integrations.normalize_bank_certificate(data.decode("ascii"))
    try:
        certificate = x509.load_der_x509_certificate(data)
    except ValueError as exc:
        raise ValueError("The certificate file is neither PEM nor DER.") from exc
    return certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")


def private_key_pem(data: bytes) -> str:
    if b"-----BEGIN" not in data:
        key = serialization.load_der_private_key(data, password=None)
        data = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                 serialization.NoEncryption())
    serialization.load_pem_private_key(data, password=None)
    return data.decode("ascii").strip() + "\n"


def public_fingerprint(data: Optional[bytes], private: bool = False) -> Optional[str]:
    """SHA-256 of the public key inside a certificate, public key or private
    key, so two encodings of the same key compare equal."""
    if not data:
        return None
    if private:
        key = (serialization.load_pem_private_key(data, password=None) if b"-----BEGIN" in data
               else serialization.load_der_private_key(data, password=None)).public_key()
    elif b"-----BEGIN CERTIFICATE" in data:
        key = x509.load_pem_x509_certificate(data).public_key()
    elif b"-----BEGIN" in data:
        key = serialization.load_pem_public_key(data)
    else:
        key = x509.load_der_x509_certificate(data).public_key()
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()


def planned(env: Settings, client_certificate: Optional[Path] = None) -> dict:
    """{model: {attribute: value}} for each integration .env configures."""
    plan: dict = {}
    if env.ICICI_API_KEY or env.ICICI_CORP_ID:
        bank = {attr: getattr(env, name) or None for name, attr in integrations.BANK_FIELDS.items()
                if attr not in ("bank_certificate_pem", "client_private_key_pem")}
        bank["base_url"] = env.ICICI_BASE_URL
        bank["encryption_enabled"] = bool(env.ICICI_ENCRYPTION_ENABLED)
        certificate = keys.bank_certificate(env)
        bank["bank_certificate_pem"] = certificate_pem(certificate) if certificate else None
        private = keys.client_private_key(env)
        bank["client_private_key_pem"] = private_key_pem(private) if private else None
        if client_certificate is not None:
            bank["client_certificate_pem"] = certificate_pem(client_certificate.expanduser().read_bytes())
        plan[BankIntegration] = bank
    if env.MATRIX_API_USERNAME:
        plan[AttendanceIntegration] = {
            "base_url": env.MATRIX_API_BASE_URL, "username": env.MATRIX_API_USERNAME,
            "password": env.MATRIX_API_PASSWORD or None, "timeout_seconds": float(env.MATRIX_API_TIMEOUT_SECONDS),
        }
    if (env.EMAIL_SMTP_AUTH_MODE or "").upper() == "OAUTH2" and env.EMAIL_OAUTH_CLIENT_ID:
        plan[OutlookIntegration] = {attr: getattr(env, name) or None
                                    for name, attr in integrations.OUTLOOK_FIELDS.items()}
    return plan


def check(env: Settings, copied: Settings, models=None) -> list[tuple[str, bool]]:
    """(setting, same?) for every setting .env has a value for, in the
    integrations that were copied (all of them when models is None)."""
    results = []
    models = set(models) if models is not None else {BankIntegration, AttendanceIntegration, OutlookIntegration}
    names = []
    if BankIntegration in models:
        names += list(integrations.BANK_FIELDS) + ["ICICI_BASE_URL", "ICICI_ENCRYPTION_ENABLED"]
    if AttendanceIntegration in models:
        names += list(integrations.ATTENDANCE_FIELDS) + ["MATRIX_API_TIMEOUT_SECONDS"]
    if OutlookIntegration in models and (env.EMAIL_SMTP_AUTH_MODE or "").upper() == "OAUTH2":
        names += list(integrations.OUTLOOK_FIELDS) + ["EMAIL_SMTP_AUTH_MODE"]
    for name in names:
        if name in ("ICICI_RSA_PUBLIC_KEY_PEM", "ICICI_RSA_PRIVATE_KEY_PEM"):
            continue
        before = getattr(env, name)
        if before in ("", None) and name not in ("ICICI_ENCRYPTION_ENABLED",):
            continue
        after = getattr(copied, name)
        same = (str(before).upper() == str(after).upper() if name == "EMAIL_SMTP_AUTH_MODE"
                else float(before) == float(after) if name == "MATRIX_API_TIMEOUT_SECONDS" else before == after)
        results.append((name, same))
    key_checks = (("ICICI bank certificate", keys.bank_certificate, False),
                  ("ICICI private key", keys.client_private_key, True)) if BankIntegration in models else ()
    for label, reader, private in key_checks:
        before = reader(env)
        if before:
            results.append((label, public_fingerprint(before, private) == public_fingerprint(reader(copied), private)))
    return results


def copy(slug: Optional[str], apply: bool, force: bool = False,
         client_certificate: Optional[Path] = None, out=sys.stdout) -> bool:
    """Returns True when everything .env configures is (or would be) copied
    and, after --apply, reads back the same."""
    env = settings
    plan = planned(env, client_certificate)
    if not plan:
        print("Nothing to copy: .env has no ICICI, Matrix or Outlook sign-in settings.", file=out)
        return True
    ok = True
    copied_models = []
    with tenancy.tenant_session(slug) as db:
        for model, values in plan.items():
            row = integrations._first(db, model)
            filled = sorted(k for k, v in values.items() if v not in (None, ""))
            label = model.__tablename__
            if row is not None and row.enabled and not force:
                print(f"{label}: already set up on Settings > Integrations; left as it is (--force replaces it).",
                      file=out)
                continue
            print(f"{label}: {'copying' if apply else 'would copy'} {', '.join(filled)}.", file=out)
            if apply:
                row = integrations.ensure(db, model)
                for attr, value in values.items():
                    setattr(row, attr, value)
                row.enabled = True
                row.updated_by = UPDATED_BY
                copied_models.append(model)
        if not apply:
            db.rollback()
            print("Dry run: nothing was changed. Add --apply to copy.", file=out)
            return True
        db.commit()
        blank = settings.model_copy(update={name: "" for name in tenancy.ENV_INTEGRATION_FIELDS})
        copied = integrations.overlay(blank, db)
    skipped = [label for label, model in (("ICICI", BankIntegration), ("Outlook sign-in", OutlookIntegration))
               if model not in plan]
    if skipped:
        print(f"Not set up in .env, so not copied (still read from .env): {', '.join(skipped)}.", file=out)
    for name, same in check(env, copied, copied_models):
        print(f"  {name}: {'same as .env' if same else 'DIFFERENT from .env'}", file=out)
        ok = ok and same
    print("Copied and checked." if ok else "Some settings differ from .env: check them on Settings > Integrations.",
          file=out)
    return ok


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Copy the .env integration settings into a customer's database.")
    parser.add_argument("--customer", help="Customer code (needed when TENANCY_MODE=multi).")
    parser.add_argument("--apply", action="store_true", help="Copy. Without it, only shows what would be copied.")
    parser.add_argument("--force", action="store_true", help="Replace integrations already set up in the app.")
    parser.add_argument("--client-certificate", type=Path,
                        help="Our certificate sent to ICICI (.cer), shown on Settings > Integrations.")
    args = parser.parse_args(argv)
    if tenancy.is_multi_tenant() and not args.customer:
        parser.error("--customer is required when TENANCY_MODE=multi.")
    try:
        return 0 if copy(args.customer, args.apply, args.force, args.client_certificate) else 1
    except (tenancy.TenancyError, ValueError, OSError) as exc:
        parser.error(str(exc))
    return 2


if __name__ == "__main__":
    sys.exit(main())
