"""ICICI payment callbacks: ICICI posts the result of a payment to our
callback URL. Every packet is decrypted (when it comes in ICICI's
encryptedKey/encryptedData envelope), recorded in icici_callbacks and
matched to the disbursement batch whose ICICI file sequence number or
unique id appears in it.

Formats recognised (Composite_Pay_API_1.23.pdf):
  ineft  iNEFT callback, pages 53-55: fileNumber, code, transStatuses[]
         with transStatus Completed (success), AckBySFMS (pending),
         Returned / Rejected / NackBySFMS / NackByHub / Failed (failed).
  upi    UPI callback, pages 20-23: TxnStatus / ResponseCode, seq-no.
  bulk   a Bulk Payment file status (FILE_SEQUENCE_NUM / FILE_STATUS), the
         same fields as the Reverse MIS response. The document has no bulk
         callback sample; ask ICICI for one.
Anything else is kept as "unknown" for a person to read.

The callback only records and annotates the batch. Per-employee statuses
still come from the Reverse MIS status check, which stays the source of
truth (a callback can be missed or repeated)."""
import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.disbursement import DisbursementBatch
from app.models.icici_callback import IciciCallback
from app.services import audit
from app.services.icici_api import encryption, error_codes, keys

logger = logging.getLogger(__name__)

SUCCESS, FAILED, PENDING, UNKNOWN = "Success", "Failed", "Pending", "Unknown"
INEFT_STATUS = {
    "completed": SUCCESS, "ackbysfms": PENDING, "returned": FAILED, "rejected": FAILED,
    "nackbysfms": FAILED, "nackbyhub": FAILED, "failed": FAILED,
}
BULK_OUTCOME = {"success": SUCCESS, "failure": FAILED, "in_progress": PENDING}
MAX_BODY_BYTES = 1024 * 1024


class CallbackError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def decode(body: bytes, settings: Settings) -> tuple[dict, bool]:
    """(payload, was_encrypted). Raises CallbackError for a body that is not
    JSON or cannot be decrypted."""
    if len(body) > MAX_BODY_BYTES:
        raise CallbackError("Callback body is larger than 1 MB.")
    try:
        data = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CallbackError(f"Callback body is not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CallbackError("Callback body is not a JSON object.")
    if "encryptedKey" in data and "encryptedData" in data:
        private_key = keys.client_private_key(settings)
        if not private_key:
            raise CallbackError("Encrypted callback received but our private key is not configured "
                                "(ICICI_CLIENT_PRIVATE_KEY_PATH).")
        algorithm = data.get("oaepHashingAlgorithm") or "NONE"
        try:
            return encryption.decrypt_response(data, private_key, algorithm), True
        except Exception as exc:  # noqa: BLE001 - any crypto/parse failure is reported the same way
            raise CallbackError(f"Could not decrypt the callback: {exc}") from exc
    return data, False


def _lower_keys(data: dict) -> dict:
    return {str(k).lower(): v for k, v in data.items()}


def classify(payload: dict) -> dict:
    """{kind, outcome, reference, status_text} for a decoded packet."""
    keys_lower = _lower_keys(payload)
    if "transstatuses" in keys_lower:
        if str(keys_lower.get("code", "0")).strip() == "1":
            remark = keys_lower.get("remark")
            return {"kind": "ineft", "outcome": FAILED, "reference": keys_lower.get("filenumber"),
                    "status_text": f"Rejected: {remark}" if remark else "Rejected"}
        statuses = [s for s in keys_lower.get("transstatuses") or [] if isinstance(s, dict)]
        outcomes = [INEFT_STATUS.get(str(s.get("transStatus", "")).strip().lower(), UNKNOWN) for s in statuses]
        if not outcomes:
            outcome = UNKNOWN
        elif FAILED in outcomes:
            outcome = FAILED
        elif PENDING in outcomes or UNKNOWN in outcomes:
            outcome = PENDING
        else:
            outcome = SUCCESS
        texts = [f"{s.get('transStatus')}" + (f" ({s.get('failureReason')})" if s.get("failureReason")
                 and str(s.get("failureReason")).upper() not in ("SUCCESS", "NO REASON") else "")
                 for s in statuses]
        return {"kind": "ineft", "outcome": outcome, "reference": keys_lower.get("filenumber"),
                "status_text": ", ".join(texts) or None}
    if "txnstatus" in keys_lower or "bankrrn" in keys_lower:
        status = str(keys_lower.get("txnstatus") or "").upper()
        code = str(keys_lower.get("responsecode") or "")
        if status == "SUCCESS" or (not status and code == "00"):
            outcome = SUCCESS
        elif status in ("REJECT", "FAILURE", "FAILED") or code == "501":
            outcome = FAILED
        else:
            outcome = PENDING
        return {"kind": "upi", "outcome": outcome,
                "reference": keys_lower.get("seq-no") or keys_lower.get("merchanttranid"),
                "status_text": f"{status or 'Status'} (code {code})" if code else status or None}
    inner = payload.get("XML") if isinstance(payload.get("XML"), dict) else payload
    inner_lower = _lower_keys(inner)
    if "file_status" in inner_lower or "file_sequence_num" in inner_lower or "fileseqnum" in inner_lower:
        described = error_codes.describe_file_status(str(inner_lower.get("file_status") or ""))
        return {"kind": "bulk", "outcome": BULK_OUTCOME.get(described["outcome"], UNKNOWN),
                "reference": inner_lower.get("file_sequence_num") or inner_lower.get("fileseqnum"),
                "status_text": described["description"] if described["code"] else None}
    return {"kind": "unknown", "outcome": UNKNOWN, "reference": None, "status_text": None}


def _strings(value: Any, found: set) -> set:
    if isinstance(value, dict):
        for item in value.values():
            _strings(item, found)
    elif isinstance(value, list):
        for item in value:
            _strings(item, found)
    elif value is not None and not isinstance(value, bool):
        text = str(value).strip()
        if text:
            found.add(text)
    return found


def match_batch(db: Session, payload: dict) -> Optional[DisbursementBatch]:
    values = _strings(payload, set())
    if not values:
        return None
    return (
        db.query(DisbursementBatch)
        .filter((DisbursementBatch.icici_file_sequence_num.in_(values))
                | (DisbursementBatch.icici_unique_id.in_(values)))
        .order_by(DisbursementBatch.id.desc())
        .first()
    )


def ip_allowed(source_ip: Optional[str], settings: Settings) -> bool:
    allowed = [ip.strip() for ip in (settings.ICICI_CALLBACK_ALLOWED_IPS or "").split(",") if ip.strip()]
    return not allowed or (source_ip or "") in allowed


def record(db: Session, body: bytes, source_ip: Optional[str], settings: Settings) -> IciciCallback:
    """Stores the packet, matches it to a batch and annotates the batch.
    Never raises for a bad packet: the error is kept on the row."""
    row = IciciCallback(received_at=_now(), source_ip=source_ip, encrypted=False)
    try:
        payload, row.encrypted = decode(body, settings)
    except CallbackError as exc:
        row.error = str(exc)
        row.payload = body[:MAX_BODY_BYTES].decode("utf-8", errors="replace")
        db.add(row)
        logger.warning("ICICI callback from %s could not be read: %s", source_ip, exc)
        return row

    row.payload = json.dumps(payload, ensure_ascii=False, default=str)
    info = classify(payload)
    row.kind, row.outcome = info["kind"], info["outcome"]
    row.reference = str(info["reference"])[:100] if info["reference"] else None
    row.status_text = str(info["status_text"])[:255] if info["status_text"] else None
    batch = match_batch(db, payload)
    db.add(row)
    if batch is not None:
        row.disbursement_batch_id = batch.id
        note = f"ICICI callback {row.received_at:%d %b %Y %H:%M} UTC: {row.outcome}"
        if row.status_text:
            note += f" - {row.status_text}"
        batch.icici_message = note
    audit.record(
        db, None, "icici.callback", entity_type="disbursement_batch",
        entity_id=batch.id if batch is not None else None,
        summary=(f"ICICI callback ({row.kind}): {row.outcome}"
                 + (f" for disbursement batch {batch.id}" if batch is not None else ", no matching batch")),
        details={"reference": row.reference, "status": row.status_text, "source_ip": source_ip},
        ip_address=source_ip,
    )
    return row
