import time
from typing import Any

import httpx
from jose import JWTError, jwt
from fastapi import HTTPException, status

from app.core.config import settings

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


_jwks_cache: dict[str, Any] | None = None
_jwks_cache_expires_at = 0.0


def get_microsoft_signing_keys() -> dict[str, Any]:
    global _jwks_cache, _jwks_cache_expires_at

    now = time.monotonic()

    if _jwks_cache is not None and now < _jwks_cache_expires_at:
        return _jwks_cache

    try:
        response = httpx.get(MICROSOFT_JWKS_URL, timeout=10.0)
        response.raise_for_status()
        jwks = response.json()

        if not isinstance(jwks.get("keys"), list):
            raise ValueError("Invalid Microsoft signing keys response")

        _jwks_cache = jwks
        _jwks_cache_expires_at = now + JWKS_CACHE_SECONDS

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

        if not claims.get("oid"):
            raise JWTError("Missing Microsoft object ID")

        scopes = claims.get("scp", "").split()
        if "access_as_user" not in scopes:
            raise JWTError("Required API permission is missing")

        return claims

    except (JWTError, StopIteration, KeyError, TypeError) as exc:
        try:
            diagnostic_claims = jwt.get_unverified_claims(token)
            print(
                "Microsoft token diagnostic:",
                f"audience={diagnostic_claims.get('aud')!r},",
                f"expected={MICROSOFT_AUDIENCE!r},",
                f"version={diagnostic_claims.get('ver')!r},",
                f"issuer={diagnostic_claims.get('iss')!r}",
            )
        except JWTError:
            print("Could not inspect Microsoft token claims.")

        print(
            f"Microsoft token validation failed: "
            f"{type(exc).__name__}: {exc}"
        )

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Microsoft access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )