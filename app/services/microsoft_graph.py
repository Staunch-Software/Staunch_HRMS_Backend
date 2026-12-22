import logging
import re
import uuid
from functools import lru_cache

import httpx
import msal

from app.core import tenancy

logger = logging.getLogger(__name__)

GRAPH_INVITATIONS_URL = "https://graph.microsoft.com/v1.0/invitations"


class MicrosoftGraphError(RuntimeError):
    """The invitation was definitely NOT created (never sent, or Graph rejected it)."""


class GraphOutcomeUnknown(MicrosoftGraphError):
    """Graph may have created the invitation and emailed the guest, but we
    cannot tell (timeout after sending, 5xx, unreadable or mismatching
    response). Callers must not assume the invitation does or does not exist."""


# Invitation statuses documented by Microsoft Graph.
_KNOWN_STATUSES = {"PendingAcceptance", "Completed", "InProgress", "Error"}

# Connection problems raised before any request bytes reached Microsoft.
_NOT_SENT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.UnsupportedProtocol,
)

_SAFE_CODE = re.compile(r"[A-Za-z0-9_.\-]{1,60}")


def _safe_error_code(response: httpx.Response) -> str:
    """Graph's short error code (e.g. Authorization_RequestDenied), or "unknown".
    The response body itself is never logged or returned."""
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return "unknown"
    return code if isinstance(code, str) and _SAFE_CODE.fullmatch(code) else "unknown"


@lru_cache(maxsize=1)
def _graph_client(tenant_id: str, client_id: str, client_secret: str):
    return msal.ConfidentialClientApplication(
        client_id=client_id,
        authority=f"https://login.microsoftonline.com/{tenant_id}",
        client_credential=client_secret,
    )


def _get_graph_access_token() -> str:
    # The customer's own Microsoft app (Settings > Integrations > Outlook).
    cfg = tenancy.integration_settings()
    tenant_id = cfg.EMAIL_OAUTH_TENANT_ID.strip()
    client_id = cfg.EMAIL_OAUTH_CLIENT_ID.strip()
    client_secret = cfg.EMAIL_OAUTH_CLIENT_SECRET

    if not tenant_id or not client_id or not client_secret:
        raise MicrosoftGraphError(
            "Microsoft Graph application credentials are not configured."
        )

    try:
        result = _graph_client(
            tenant_id, client_id, client_secret
        ).acquire_token_for_client(
            scopes=["https://graph.microsoft.com/.default"]
        )
    except Exception as exc:
        logger.error(
            "Microsoft Graph token request failed: %s",
            type(exc).__name__,
        )
        raise MicrosoftGraphError(
            "Could not authenticate with Microsoft Graph."
        ) from None

    token = result.get("access_token")
    if not token:
        logger.error(
            "Microsoft Graph token request failed. Error: %s",
            result.get("error", "unknown"),
        )
        raise MicrosoftGraphError(
            "Microsoft Graph did not issue an application access token."
        )

    return token


def create_guest_invitation(email: str, display_name: str) -> dict:
    """Create a NEW guest invitation (POST /invitations) and email the guest.

    Required application permission: ``User.Invite.All`` (least privileged).

    This deliberately never sends ``resetRedemption``. Per Microsoft, resetting
    redemption applies to a guest who already redeemed, needs the existing
    guest's object ID, and needs ``User.ReadWrite.All`` (and fails app-only when
    the guest holds directory roles). That is a separate, explicit operation.

    Microsoft does not document that repeating this call for the same email
    returns the same guest object ID, so callers must compare the returned ID
    with any existing mapping instead of assuming it.

    Raises ``MicrosoftGraphError`` when the invitation was definitely not
    created and ``GraphOutcomeUnknown`` when its existence cannot be known.
    """
    email = email.strip().lower()
    display_name = display_name.strip()

    if not email:
        raise ValueError("An invitation email address is required.")

    if not display_name:
        raise ValueError("An employee display name is required.")

    redirect_url = f"{tenancy.public_base_url().rstrip('/')}/login"

    payload = {
        "invitedUserEmailAddress": email,
        "invitedUserDisplayName": display_name,
        "inviteRedirectUrl": redirect_url,
        "sendInvitationMessage": True,
    }

    # Token problems happen before anything is sent: definite failure.
    token = _get_graph_access_token()

    try:
        response = httpx.post(
            GRAPH_INVITATIONS_URL,
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(20.0, connect=5.0),
        )
    except _NOT_SENT_ERRORS as exc:
        logger.error(
            "Microsoft Graph invitation request was not sent: %s",
            type(exc).__name__,
        )
        raise MicrosoftGraphError(
            "Could not contact Microsoft Graph to create the invitation."
        ) from None
    except httpx.HTTPError as exc:
        # Read/write timeouts and dropped connections: the request may have
        # been processed.
        logger.error(
            "Microsoft Graph invitation outcome unknown: %s",
            type(exc).__name__,
        )
        raise GraphOutcomeUnknown(
            "Microsoft Graph did not answer; the invitation may or may not exist."
        ) from None

    if not 200 <= response.status_code < 300:
        error_code = _safe_error_code(response)
        logger.error(
            "Microsoft Graph invitation failed. HTTP %s, code: %s",
            response.status_code,
            error_code,
        )
        if 400 <= response.status_code < 500:
            # Includes 429: the request was refused, nothing was created.
            raise MicrosoftGraphError(
                f"Microsoft Graph invitation failed ({error_code})."
            )
        # 5xx and anything else unexpected: Graph may have done the work.
        raise GraphOutcomeUnknown(
            f"Microsoft Graph invitation outcome unknown ({error_code})."
        )

    # From here Graph accepted the request, so an invitation (and a guest) may
    # exist. Any response we cannot fully trust is an unknown outcome.
    try:
        data = response.json()
    except ValueError:
        raise GraphOutcomeUnknown(
            "Microsoft Graph returned an unreadable invitation response."
        ) from None

    if not isinstance(data, dict):
        raise GraphOutcomeUnknown("Microsoft Graph returned an unexpected response.")

    invited_user = data.get("invitedUser")
    invited_user = invited_user if isinstance(invited_user, dict) else {}
    invitation_id = data.get("id")
    guest_object_id = invited_user.get("id")

    if (
        not isinstance(invitation_id, str)
        or not invitation_id
        or len(invitation_id) > 255
        or not isinstance(guest_object_id, str)
    ):
        raise GraphOutcomeUnknown(
            "Microsoft Graph returned an incomplete invitation response."
        )

    # The guest object ID is later compared with the token's "oid" claim,
    # so it must be a well-formed GUID.
    try:
        guest_object_id = str(uuid.UUID(guest_object_id))
    except ValueError:
        raise GraphOutcomeUnknown(
            "Microsoft Graph returned an invalid guest object ID."
        ) from None

    invited_email = data.get("invitedUserEmailAddress")
    if not isinstance(invited_email, str) or invited_email.strip().lower() != email:
        raise GraphOutcomeUnknown(
            "Microsoft Graph response does not match the invitation request."
        )

    graph_status = data.get("status")
    if graph_status not in _KNOWN_STATUSES:
        raise GraphOutcomeUnknown(
            "Microsoft Graph returned an unrecognised invitation status."
        )

    return {
        "invitation_id": invitation_id,
        "guest_object_id": guest_object_id,
        "status": graph_status,
        "email": email,
    }
