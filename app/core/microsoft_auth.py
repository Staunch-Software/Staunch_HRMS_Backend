import logging
import time
from typing import Any

import httpx
from jose import JWTError, jwt
from fastapi import HTTPException, status

logger = logging.getLogger(__name__)

# Microsoft sign-in is set per customer (Settings > Sign-in), so the tenant
# and app come with each call; signing keys are cached per tenant.
JWKS_CACHE_SECONDS = 3600
# Unknown signing key IDs may trigger a refresh, but not more often than this.
JWKS_FORCE_REFRESH_MIN_SECONDS = 60

_jwks: dict[str, tuple[dict[str, Any], float, float]] = {}  # tenant -> (keys, expires_at, fetched_at)


def _authority(tenant_id: str) -> str:
    return f"https://login.microsoftonline.com/{tenant_id}"


def get_microsoft_signing_keys(tenant_id: str, force_refresh: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    cached = _jwks.get(tenant_id)
    if cached is not None:
        keys, expires_at, fetched_at = cached
        if force_refresh:
            if now - fetched_at < JWKS_FORCE_REFRESH_MIN_SECONDS:
                return keys
        elif now < expires_at:
            return keys
    try:
        response = httpx.get(f"{_authority(tenant_id)}/discovery/v2.0/keys", timeout=10.0)
        response.raise_for_status()
        jwks = response.json()
        if not isinstance(jwks.get("keys"), list):
            raise ValueError("Invalid Microsoft signing keys response")
    except (httpx.HTTPError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Microsoft authentication service is temporarily unavailable.",
        )
    _jwks[tenant_id] = (jwks, now + JWKS_CACHE_SECONDS, now)
    return jwks


def validate_microsoft_access_token(token: str, config) -> dict[str, Any]:
    """Claims of a Microsoft access token issued for this customer's app
    (config: app.services.sign_in.MicrosoftConfig); 401 otherwise."""
    tenant_id, audience = config.tenant_id, config.client_id

    try:
        unverified_header = jwt.get_unverified_header(token)

        if unverified_header.get("alg") != "RS256":
            raise JWTError("Unsupported signing algorithm")

        kid = unverified_header.get("kid")
        if not kid:
            raise JWTError("Missing signing key ID")

        jwks = get_microsoft_signing_keys(tenant_id)

        signing_key = next(
            (key for key in jwks["keys"] if key.get("kid") == kid),
            None,
        )

        if signing_key is None:
            # Microsoft may have rotated its keys; refresh once before failing.
            jwks = get_microsoft_signing_keys(tenant_id, force_refresh=True)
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
            audience=audience,
            issuer=f"{_authority(tenant_id)}/v2.0",
            options={
                "verify_signature": True,
                "verify_aud": True,
                "verify_iss": True,
                "verify_exp": True,
                "verify_nbf": True,
            },
        )

        if str(claims.get("tid", "")).lower() != tenant_id:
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
                audience,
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