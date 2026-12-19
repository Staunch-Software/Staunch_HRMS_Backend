"""Public endpoint ICICI posts payment results to:

    POST https://<domain>/api/v1/icici/callback/<ICICI_CALLBACK_TOKEN>

No login: ICICI cannot sign in. It is protected by the secret token in the
path (a wrong or unset token answers 404, as if the URL did not exist) and,
when ICICI_CALLBACK_ALLOWED_IPS is set, by ICICI's source addresses. A GET
on the same URL answers {"status": "ok"} so ICICI can test that it is
reachable. See app/services/icici_api/callbacks.py."""
import hmac
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.tenancy import integration_settings
from app.core.db import get_db
from app.services.icici_api import callbacks

logger = logging.getLogger(__name__)
router = APIRouter(tags=["icici-callback"])


def _check_token(token: str, db: Session) -> None:
    expected = integration_settings(db).ICICI_CALLBACK_TOKEN or ""
    if not expected or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=404, detail="Not Found")


LOCAL_PROXIES = {"127.0.0.1", "::1"}


def _source_ip(request: Request) -> str:
    """The caller's address. X-Forwarded-For is trusted only from a reverse
    proxy on this machine (IIS / nginx), and then its last entry: the one the
    proxy itself added, which the caller cannot forge."""
    direct = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and direct in LOCAL_PROXIES:
        return forwarded.split(",")[-1].strip()
    return direct


@router.get("/icici/callback/{token}", include_in_schema=False)
def callback_ping(token: str, db: Session = Depends(get_db)):
    _check_token(token, db)
    return {"status": "ok"}


@router.post("/icici/callback/{token}", include_in_schema=False)
async def receive_callback(token: str, request: Request, db: Session = Depends(get_db)):
    _check_token(token, db)
    settings = integration_settings(db)
    source_ip = _source_ip(request)
    if not callbacks.ip_allowed(source_ip, settings):
        logger.warning("ICICI callback refused from %s (not in ICICI_CALLBACK_ALLOWED_IPS)", source_ip)
        raise HTTPException(status_code=403, detail="Forbidden")
    body = await request.body()
    row = callbacks.record(db, body, source_ip, settings)
    db.commit()
    return {"status": "SUCCESS" if row.error is None else "RECEIVED", "id": row.id}
