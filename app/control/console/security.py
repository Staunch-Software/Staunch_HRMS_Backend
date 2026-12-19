"""Provider console sign-in: password, then a 6-digit authenticator code
(TOTP, RFC 6238). Console tokens are signed with their own key, so a
customer's token can never be used here and a console token never works on
a customer site."""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from app.control.db import control_session
from app.control.models import ProviderAudit, ProviderUser
from app.control.registry import normalize_host
from app.control.sealing import unseal
from app.core import tenancy
from app.core.config import settings

ROLE_OWNER = "Owner"
ROLE_SUPPORT = "Support"
ROLE_BILLING = "Billing"
ROLES = (ROLE_OWNER, ROLE_SUPPORT, ROLE_BILLING)

AUD_ACCESS = "console"
AUD_CHALLENGE = "console-2fa"
CHALLENGE_MINUTES = 5
TOTP_STEP = 30
TOTP_DIGITS = 6
TOTP_ISSUER = "Staunch HRMS Console"

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/control-api/auth/login", auto_error=False)


def _signing_key() -> str:
    return hmac.new(settings.JWT_SECRET_KEY.encode(), b"provider-console", hashlib.sha256).hexdigest()


def _unauthorized(detail: str = "Sign in again.") -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail,
                         headers={"WWW-Authenticate": "Bearer"})


# --- TOTP ----------------------------------------------------------------------

def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp_code(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** TOTP_DIGITS)
    return f"{value:0{TOTP_DIGITS}d}"


def current_step(now: Optional[float] = None) -> int:
    return int((time.time() if now is None else now) // TOTP_STEP)


def check_totp(user: ProviderUser, code: str, now: Optional[float] = None) -> bool:
    """Accepts the current code and one step either side, each only once."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != TOTP_DIGITS or not user.totp_secret_sealed:
        return False
    secret = unseal(user.totp_secret_sealed)
    step = current_step(now)
    for candidate in (step - 1, step, step + 1):
        if candidate > (user.totp_last_step or 0) and hmac.compare_digest(totp_code(secret, candidate), code):
            user.totp_last_step = candidate
            return True
    return False


def otpauth_uri(username: str, secret: str) -> str:
    label = quote(f"{TOTP_ISSUER}:{username}")
    return (f"otpauth://totp/{label}?secret={secret}&issuer={quote(TOTP_ISSUER)}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}")


# --- tokens --------------------------------------------------------------------

def issue_access_token(user: ProviderUser) -> str:
    expire = datetime.now(timezone.utc) + timedelta(hours=settings.CONSOLE_TOKEN_HOURS)
    claims = {"sub": user.username, "aud": AUD_ACCESS, "tv": user.token_version or 0, "role": user.role,
              "exp": expire}
    return jwt.encode(claims, _signing_key(), algorithm=settings.JWT_ALGORITHM)


def issue_challenge(user: ProviderUser, stage: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=CHALLENGE_MINUTES)
    claims = {"sub": user.username, "aud": AUD_CHALLENGE, "stage": stage, "tv": user.token_version or 0,
              "exp": expire}
    return jwt.encode(claims, _signing_key(), algorithm=settings.JWT_ALGORITHM)


def _decode(token: str, audience: str) -> dict:
    try:
        claims = jwt.decode(token, _signing_key(), algorithms=[settings.JWT_ALGORITHM], audience=audience)
    except JWTError:
        raise _unauthorized()
    if not claims.get("sub"):
        raise _unauthorized()
    return claims


def user_for_claims(session: Session, claims: dict) -> ProviderUser:
    user = session.query(ProviderUser).filter(ProviderUser.username == claims["sub"]).first()
    if user is None or not user.is_active or int(claims.get("tv") or 0) != (user.token_version or 0):
        raise _unauthorized()
    return user


def challenge_user(session: Session, token: str, stage: str) -> ProviderUser:
    claims = _decode(token, AUD_CHALLENGE)
    if claims.get("stage") != stage:
        raise _unauthorized("Start the sign-in again.")
    return user_for_claims(session, claims)


# --- request dependencies --------------------------------------------------------

def require_console_host(request: Request) -> None:
    """The console API exists only in multi mode, on the console host names.
    Anywhere else it is indistinguishable from a missing page."""
    host = normalize_host(request.headers.get("host"))
    if not tenancy.is_multi_tenant() or host not in settings.console_hosts:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def get_session():
    with control_session() as session:
        yield session


def current_provider_user(token: Optional[str] = Depends(oauth2_scheme),
                          session: Session = Depends(get_session)) -> ProviderUser:
    if not token:
        raise _unauthorized()
    return user_for_claims(session, _decode(token, AUD_ACCESS))


def require_role(*roles: str):
    def dependency(user: ProviderUser = Depends(current_provider_user)) -> ProviderUser:
        if user.must_change_password:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Password change required")
        if roles and user.role not in roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail=f"This needs the {' or '.join(roles)} role.")
        return user
    return dependency


any_role = require_role()
owner_only = require_role(ROLE_OWNER)


# --- audit ---------------------------------------------------------------------

def record(session: Session, actor: str, action: str, summary: str, tenant_slug: Optional[str] = None,
           request: Optional[Request] = None) -> None:
    ip = request.client.host if request is not None and request.client else None
    session.add(ProviderAudit(actor=actor, action=action, summary=summary[:4000], tenant_slug=tenant_slug,
                              ip_address=ip))
