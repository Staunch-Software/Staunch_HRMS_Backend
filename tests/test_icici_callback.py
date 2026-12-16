"""ICICI payment callback (POST /api/v1/icici/callback/<token>), the key
loading for certificates and the key generation script. Synthetic keys and
packets only; nothing reaches ICICI."""
import base64
import json
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from app.core.config import settings as app_settings
from app.models.audit import AuditLog
from app.models.disbursement import DisbursementBatch
from app.models.icici_callback import IciciCallback
from app.models.pay_schedule import PaySchedule
from app.models.payroll_run import PayrollRun
from app.services.icici_api import encryption

TOKEN = "test-callback-token-123"
URL = f"/api/v1/icici/callback/{TOKEN}"
BACKEND = Path(__file__).resolve().parents[1]

INEFT_RETURNED = {
    "dateTime": "2026-12-07 16:07:36", "fileNumber": "APIG20261207AGGRID01NEFT0001", "code": "0", "remark": [],
    "transStatuses": [{"messageType": "N06", "srNo": "ICICN62026120713224456", "processingDate": "2026-12-07 16:07:28",
                       "failureReason": "(R05)BENEFICIARY NAME DIFFERS", "transStatus": "Returned",
                       "paymentType": "NS"}],
    "tranCode": "308814300031", "fileType": "TRN", "requestor": "APIG",
}


@pytest.fixture()
def token(monkeypatch):
    monkeypatch.setattr(app_settings, "ICICI_CALLBACK_TOKEN", TOKEN)
    monkeypatch.setattr(app_settings, "ICICI_CALLBACK_ALLOWED_IPS", "")


@pytest.fixture()
def key_pair(tmp_path, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "client.key"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                       serialization.NoEncryption()))
    monkeypatch.setattr(app_settings, "ICICI_RSA_PRIVATE_KEY_PEM", "")
    monkeypatch.setattr(app_settings, "ICICI_CLIENT_PRIVATE_KEY_PATH", str(path))
    return key


def _batch(db, file_seq=None, unique_id=None):
    schedule = PaySchedule(schedule_name="Monthly", pay_frequency="Monthly", payment_day_rule={"type": "LastDayOfMonth"},
                           holiday_adjustment="Before", is_active=True, applies_to=None)
    db.add(schedule)
    db.flush()
    run = PayrollRun(pay_schedule_id=schedule.id, period_start=date(2026, 11, 1), period_end=date(2026, 11, 30),
                     pay_date=date(2026, 12, 1), status="Approved")
    db.add(run)
    db.flush()
    batch = DisbursementBatch(
        payroll_run_id=run.id, format_key="icici_bulk_salary_txt_v1", file_name="salary.txt", status="Submitted",
        total_amount=1000, total_employee_count=1, generated_at=datetime.now(timezone.utc), checksum="x" * 64,
        file_path="generated_files/salary.txt", icici_file_sequence_num=file_seq, icici_unique_id=unique_id,
    )
    db.add(batch)
    db.commit()
    return batch


def _encrypt_like_icici(payload: dict, public_key) -> dict:
    """ICICI -> client: session key under our public key, IV as the first 16
    bytes of encryptedData (Composite_Pay_API_1.23.pdf page 78)."""
    session_key, iv = os.urandom(16), os.urandom(16)
    data = encryption.aes_cbc_encrypt(json.dumps(payload).encode(), session_key, iv)
    return {"requestId": "", "service": "", "oaepHashingAlgorithm": "NONE", "iv": "",
            "encryptedKey": base64.b64encode(public_key.encrypt(session_key, padding.PKCS1v15())).decode(),
            "encryptedData": base64.b64encode(iv + data).decode(), "clientInfo": "", "optionalParam": ""}


def test_callback_is_hidden_without_the_right_token(client, monkeypatch):
    monkeypatch.setattr(app_settings, "ICICI_CALLBACK_TOKEN", "")
    assert client.post(URL, json={}, headers={"Authorization": ""}).status_code == 404
    monkeypatch.setattr(app_settings, "ICICI_CALLBACK_TOKEN", TOKEN)
    assert client.post("/api/v1/icici/callback/wrong", json={}, headers={"Authorization": ""}).status_code == 404
    ping = client.get(URL, headers={"Authorization": ""})
    assert ping.status_code == 200 and ping.json() == {"status": "ok"}


def test_plain_ineft_callback_is_recorded_and_matched(client, db_session, token):
    batch = _batch(db_session, file_seq="APIG20261207AGGRID01NEFT0001")
    response = client.post(URL, json=INEFT_RETURNED, headers={"Authorization": ""})
    assert response.status_code == 200
    assert response.json()["status"] == "SUCCESS"
    row = db_session.query(IciciCallback).one()
    assert (row.kind, row.outcome, row.disbursement_batch_id) == ("ineft", "Failed", batch.id)
    assert row.status_text == "Returned ((R05)BENEFICIARY NAME DIFFERS)"
    assert json.loads(row.payload)["tranCode"] == "308814300031"
    db_session.refresh(batch)
    assert batch.icici_message.endswith("Failed - Returned ((R05)BENEFICIARY NAME DIFFERS)")
    entry = db_session.query(AuditLog).filter(AuditLog.action == "icici.callback").one()
    assert f"batch {batch.id}" in entry.summary


def test_encrypted_bulk_callback_is_decrypted(client, db_session, token, key_pair):
    batch = _batch(db_session, file_seq="40123", unique_id="BATCH1-ABC")
    packet = {"XML": {"FILE_SEQUENCE_NUM": "40123", "FILE_STATUS": "", "UNIQUEID": "BATCH1-ABC"}}
    envelope = _encrypt_like_icici(packet, key_pair.public_key())
    assert client.post(URL, json=envelope, headers={"Authorization": ""}).status_code == 200
    row = db_session.query(IciciCallback).one()
    assert row.encrypted is True
    assert row.kind == "bulk" and row.reference == "40123"
    assert row.disbursement_batch_id == batch.id


def test_upi_callback_outcomes(client, db_session, token):
    for status, code, expected in (("SUCCESS", "00", "Success"), ("REJECT", "U29", "Failed")):
        client.post(URL, json={"TxnStatus": status, "ResponseCode": code, "BankRRN": "1", "seq-no": f"S-{code}"},
                    headers={"Authorization": ""})
    rows = db_session.query(IciciCallback).order_by(IciciCallback.id).all()
    assert [(r.kind, r.outcome, r.reference) for r in rows] == [("upi", "Success", "S-00"), ("upi", "Failed", "S-U29")]


def test_unreadable_callback_is_kept_with_the_error(client, db_session, token):
    response = client.post(URL, content=b"not json", headers={"Authorization": "", "Content-Type": "text/plain"})
    assert response.status_code == 200 and response.json()["status"] == "RECEIVED"
    row = db_session.query(IciciCallback).one()
    assert "not JSON" in row.error and row.payload == "not json"


def test_encrypted_callback_without_our_key_is_kept_with_the_error(client, db_session, token, monkeypatch):
    monkeypatch.setattr(app_settings, "ICICI_RSA_PRIVATE_KEY_PEM", "")
    monkeypatch.setattr(app_settings, "ICICI_CLIENT_PRIVATE_KEY_PATH", "")
    client.post(URL, json={"encryptedKey": "x", "encryptedData": "y"}, headers={"Authorization": ""})
    assert "private key is not configured" in db_session.query(IciciCallback).one().error


def test_ip_allow_list(client, db_session, token, monkeypatch):
    monkeypatch.setattr(app_settings, "ICICI_CALLBACK_ALLOWED_IPS", "203.0.113.10, 203.0.113.11")
    # The test client connects as "testclient"; a forged X-Forwarded-For is ignored
    # because the request did not come through a proxy on this machine.
    response = client.post(URL, json=INEFT_RETURNED, headers={"Authorization": "", "X-Forwarded-For": "203.0.113.10"})
    assert response.status_code == 403
    assert db_session.query(IciciCallback).count() == 0


def test_bank_certificate_and_der_keys_load():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "icici-test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now.replace(year=now.year + 1))
            .sign(key, hashes.SHA256()))
    for data in (cert.public_bytes(serialization.Encoding.PEM), cert.public_bytes(serialization.Encoding.DER),
                 key.public_key().public_bytes(serialization.Encoding.PEM,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)):
        envelope = encryption.build_encrypted_request({"a": 1}, data, "Test")
        session_key = key.decrypt(base64.b64decode(envelope["encryptedKey"]), padding.PKCS1v15())
        plain = encryption.aes_cbc_decrypt(base64.b64decode(envelope["encryptedData"]), session_key,
                                           base64.b64decode(envelope["iv"]))
        assert json.loads(plain) == {"a": 1}


def test_generate_keys_script(tmp_path):
    out = tmp_path / "keys"
    result = subprocess.run([sys.executable, "scripts/generate_icici_keys.py", "--out", str(out)], cwd=BACKEND,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    cert = x509.load_pem_x509_certificate((out / "staunch_icici.cer").read_bytes())
    assert cert.public_key().key_size == 4096
    key = encryption.load_private_key((out / "staunch_icici_private.key").read_bytes())
    assert key.public_key().public_numbers() == cert.public_key().public_numbers()
    again = subprocess.run([sys.executable, "scripts/generate_icici_keys.py", "--out", str(out)], cwd=BACKEND,
                           capture_output=True, text=True, timeout=120)
    assert again.returncode == 2 and "not overwritten" in again.stdout
    inside = subprocess.run([sys.executable, "scripts/generate_icici_keys.py", "--out", str(BACKEND / "x")],
                            cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert inside.returncode == 2 and not (BACKEND / "x").exists()
