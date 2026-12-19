"""Cloudflare Turnstile check for the public apply form and the pre-joining
code request. Off while TURNSTILE_SECRET_KEY is blank."""
import json
import urllib.parse
import urllib.request

from fastapi import HTTPException, Request

from app.core.config import settings

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
HEADER = "X-Captcha-Token"


def enabled() -> bool:
    return bool((settings.TURNSTILE_SECRET_KEY or "").strip() and (settings.TURNSTILE_SITE_KEY or "").strip())


def site_key() -> str:
    return settings.TURNSTILE_SITE_KEY.strip() if enabled() else ""


def siteverify(token: str, remote_ip: str) -> dict:
    data = urllib.parse.urlencode({"secret": settings.TURNSTILE_SECRET_KEY.strip(), "response": token,
                                   "remoteip": remote_ip}).encode()
    with urllib.request.urlopen(VERIFY_URL, data, timeout=10) as response:
        return json.load(response)


def verify(request: Request, action: str) -> None:
    if not enabled():
        return
    token = request.headers.get(HEADER, "")
    if not token or len(token) > 2048:
        raise HTTPException(400, "Complete the verification check and try again.")
    try:
        result = siteverify(token, request.client.host if request.client else "")
    except (OSError, ValueError):
        raise HTTPException(503, "Verification is unavailable right now. Try again shortly.") from None
    if result.get("success") is not True or (result.get("action") and result["action"] != action):
        raise HTTPException(400, "Verification failed. Try again.")
