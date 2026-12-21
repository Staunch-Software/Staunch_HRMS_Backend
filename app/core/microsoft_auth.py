import logging
import time
from typing import Any

import httpx
from jose import JWTError, jwt
from fastapi import HTTPException, status

from app.core.config import settings

logger = logging.getLogger(__name__)

MICROSOFT_AUTHORITY = (
    f"https://login.microsoftonline.com/"
    f"{settings.MICROSOFT_SSO_TENANT_ID}"
)

MICROSOFT_JWKS_URL = (
    f"{MICROSOFT_AUTHORITY}/discovery/v2.0/keys"
)

MICROSOFT_ISSUER = (
    f"{MICROSOFT_AUTHORITY}/v2.0"
)

MICROSOFT_AUDIENCE = settings.MICROSOFT_SSO_CLIENT_ID

JWKS_CACHE_SECONDS = 3600
# Unknown signing key IDs may trigger a refresh, but not more often than this.
JWKS_FORCE_REFRESH_MIN_SECONDS = 60


_jwks_cache: dict[str, Any] | None = None
_jwks_cache_expires_at = 0.0
_jwks_fetched_at = 0.0


def get_microsoft_signing_keys(force_refresh: bool = False) -> dict[str, Any]:
    global _jwks_cache, _jwks_cache_expires_at, _jwks_fetched_at

    now = time.monotonic()

    if _jwks_cache is not None:
        if force_refresh:
            if now - _jwks_fetched_at < JWKS_FORCE_REFRESH_MIN_SECONDS:
                return _jwks_cache
        elif now < _jwks_cache_expires_at:
            return _jwks_cache

    try:
        response = httpx.get(MICROSOFT_JWKS_URL, timeout=10.0)
        response.raise_for_status()
        jwks = response.json()

        if not isinstance(jwks.get("keys"), list):
            raise ValueError("Invalid Microsoft signing keys response")

        _jwks_cache = jwks
        _jwks_cache_expires_at = now + JWKS_CACHE_SECONDS
        _jwks_fetched_at = now

        return jwks

    except (httpx.HTTPError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Microsoft authentication service is temporarily unavailable.",
        )

def validate_microsoft_access_token(token: str) -> dict[str, Any]:
    if not MICROSOFT_AUDIENCE or not settings.MICROSOFT_SSO_TENANT_ID:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Microsoft SSO is not configured.",
        )

    try:
        unverified_header = jwt.get_unverified_header(token)

        if unverified_header.get("alg") != "RS256":
            raise JWTError("Unsupported signing algorithm")

        kid = unverified_header.get("kid")
        if not kid:
            raise JWTError("Missing signing key ID")

        jwks = get_microsoft_signing_keys()

        signing_key = next(
            (key for key in jwks["keys"] if key.get("kid") == kid),
            None,
        )

        if signing_key is None:
            # Microsoft may have rotated its keys; refresh once before failing.
            jwks = get_microsoft_signing_keys(force_refresh=True)
            signing_key = next(
                (key for key in jwks["keys"] if key.get("kid") == kid),
                None,
            )

        if signing_key is None:
            raise JWTError("Microsoft signing key not found")

        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            audience=MICROSOFT_AUDIENCE,
            issuer=MICROSOFT_ISSUER,
            options={
                "verify_signature": True,
                "verify_aud": True,
                "verify_iss": True,
                "verify_exp": True,
                "verify_nbf": True,
            },
        )

        if claims.get("tid") != settings.MICROSOFT_SSO_TENANT_ID:
            raise JWTError("Invalid tenant")

        if claims.get("ver") != "2.0":
            raise JWTError("Invalid token version")

        if not isinstance(claims.get("oid"), str) or not claims["oid"]:
            raise JWTError("Missing Microsoft object ID")

        scp = claims.get("scp")
        scopes = scp.split() if isinstance(scp, str) else []
        if "access_as_user" not in scopes:
            raise JWTError("Required API permission is missing")

        return claims

    except (JWTError, StopIteration, KeyError, TypeError) as exc:
        try:
            diagnostic_claims = jwt.get_unverified_claims(token)
            logger.warning(
                "Microsoft token diagnostic: audience=%r, expected=%r, version=%r, issuer=%r",
                diagnostic_claims.get("aud"),
                MICROSOFT_AUDIENCE,
                diagnostic_claims.get("ver"),
                diagnostic_claims.get("iss"),
            )
        except JWTError:
            logger.warning("Could not inspect Microsoft token claims.")

        logger.warning(
            "Microsoft token validation failed: %s: %s", type(exc).__name__, exc
        )

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Microsoft access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )