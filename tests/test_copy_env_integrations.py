"""W10: the one-time copy of .env integration settings into the Staunch
customer's database."""
import io

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from app.control.copy_env_integrations import copy
from app.core import tenancy
from app.core.config import settings
from app.models.integration import AttendanceIntegration, BankIntegration
from app.services import integrations
from tests.saas_helpers import customers  # noqa: F401

API_KEY = "test-api-key-not-real"
MATRIX_PASSWORD = "test-matrix-password"


def _env(monkeypatch, tmp_path):
    ours = integrations.generate_client_keys("hrms.test", "Test Ltd", days=30)
    bank = integrations.generate_client_keys("bank.test", "Bank", days=30)
    private_path = tmp_path / "client.key"
    private_path.write_text(ours.private_key_pem)
    bank_path = tmp_path / "bank.cer"
    bank_path.write_bytes(x509.load_pem_x509_certificate(bank.certificate_pem.encode())
                          .public_bytes(serialization.Encoding.DER))
    client_cer = tmp_path / "ours.cer"
    client_cer.write_text(ours.certificate_pem)
    for name, value in {
        "ICICI_API_KEY": API_KEY, "ICICI_CORP_ID": "CORP1", "ICICI_USER_ID": "USER1", "ICICI_AGGR_ID": "AGGR1",
        "ICICI_AGGR_NAME": "TEST", "ICICI_URN": "URN1", "ICICI_BASE_URL": "https://apibankingone.icicibank.com",
        "ICICI_ENCRYPTION_ENABLED": True, "ICICI_BANK_CERT_PATH": str(bank_path),
        "ICICI_CLIENT_PRIVATE_KEY_PATH": str(private_path), "ICICI_CALLBACK_TOKEN": "test-callback-token",
        "ICICI_CALLBACK_ALLOWED_IPS": "203.0.113.5", "MATRIX_API_USERNAME": "matrix",
        "MATRIX_API_PASSWORD": MATRIX_PASSWORD,
    }.items():
        monkeypatch.setattr(settings, name, value)
    return client_cer


def test_dry_run_changes_nothing(customers, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    out = io.StringIO()
    assert copy("alpha", apply=False, out=out)
    assert "would copy" in out.getvalue()
    with tenancy.tenant_session("alpha") as db:
        assert db.query(BankIntegration).count() == 0


def test_apply_copies_and_reads_back_the_same(customers, monkeypatch, tmp_path):
    client_cer = _env(monkeypatch, tmp_path)
    out = io.StringIO()
    assert copy("alpha", apply=True, client_certificate=client_cer, out=out), out.getvalue()
    text = out.getvalue()
    assert "DIFFERENT" not in text and "Copied and checked." in text
    assert API_KEY not in text and MATRIX_PASSWORD not in text and "BEGIN" not in text
    with tenancy.tenant_session("alpha") as db:
        bank = db.query(BankIntegration).one()
        assert bank.enabled and bank.callback_token == "test-callback-token"
        assert bank.bank_certificate_pem.startswith("-----BEGIN CERTIFICATE")
        assert bank.client_certificate_pem.startswith("-----BEGIN CERTIFICATE")
        assert db.query(AttendanceIntegration).one().password == MATRIX_PASSWORD
    # The copy is what the customer now uses, even with .env emptied.
    for name in tenancy.ENV_INTEGRATION_FIELDS:
        monkeypatch.setattr(settings, name, "")
    with tenancy.tenant_session("alpha") as db:
        live = tenancy.integration_settings(db)
        assert live.ICICI_API_KEY == API_KEY and live.MATRIX_API_PASSWORD == MATRIX_PASSWORD


def test_integrations_already_set_up_are_left_alone(customers, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    with tenancy.tenant_session("alpha") as db:
        db.add(BankIntegration(enabled=True, corp_id="SET-IN-APP"))
        db.commit()
    out = io.StringIO()
    copy("alpha", apply=True, out=out)
    assert "left as it is" in out.getvalue()
    with tenancy.tenant_session("alpha") as db:
        assert db.query(BankIntegration).one().corp_id == "SET-IN-APP"


def test_only_copied_integrations_are_checked(customers, monkeypatch, tmp_path):
    # ICICI not set up yet (no API key or corporate ID), but a callback token
    # exists: only Matrix is copied, and nothing is reported as different.
    for name, value in {"ICICI_API_KEY": "", "ICICI_CORP_ID": "", "ICICI_CALLBACK_TOKEN": "test-callback-token",
                        "MATRIX_API_USERNAME": "matrix", "MATRIX_API_PASSWORD": MATRIX_PASSWORD}.items():
        monkeypatch.setattr(settings, name, value)
    out = io.StringIO()
    assert copy("alpha", apply=True, out=out), out.getvalue()
    text = out.getvalue()
    assert "DIFFERENT" not in text and "ICICI" in text and "still read from .env" in text
    with tenancy.tenant_session("alpha") as db:
        assert db.query(BankIntegration).count() == 0
