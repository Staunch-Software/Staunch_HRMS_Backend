"""Company-code lookup for the mobile app: GET /api/discover/<code>.

The one control-plane API open to the public. It answers a single code at a
time with the company's display name, logo address and API address, and has no
way to list customers. A caller that tries too many unknown codes is refused
for a while, so codes cannot be guessed by brute force."""
import threading
import time
from collections import deque

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.control.registry import normalize_host
from app.control.service import SLUG_RE
from app.core import tenancy
from app.core.config import settings
from app.core.security import client_ip
from app.core.tenancy import STATUS_ACTIVE, STATUS_SUSPENDED

WINDOW_SECONDS = 600
# Suspended customers resolve so their staff see "account suspended" at
# sign-in instead of "unknown company"; customers being set up or removed do not.
DISCOVERABLE = frozenset({STATUS_ACTIVE, STATUS_SUSPENDED})
NOT_FOUND = "No company uses this code. Check it with your HR team."

_failures: dict[str, deque] = {}
_lock = threading.Lock()


def require_discovery_host(request: Request) -> None:
    host = normalize_host(request.headers.get("host"))
    if not tenancy.is_multi_tenant() or host not in settings.discovery_hosts:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def _recent(caller: str, now: float) -> deque:
    window = _failures.setdefault(caller, deque())
    while window and window[0] <= now - WINDOW_SECONDS:
        window.popleft()
    return window


def _blocked(caller: str) -> bool:
    with _lock:
        window = _recent(caller, time.monotonic())
        if not window:
            _failures.pop(caller, None)
        return len(window) >= max(settings.DISCOVERY_FAILURE_LIMIT, 1)


def _count_failure(caller: str) -> None:
    with _lock:
        now = time.monotonic()
        _recent(caller, now).append(now)


def reset() -> None:
    with _lock:
        _failures.clear()


router = APIRouter(prefix="/api/discover", tags=["discover"], dependencies=[Depends(require_discovery_host)])


@router.get("/{code}")
def discover(code: str, request: Request):
    caller = client_ip(request) or "unknown"
    if _blocked(caller):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail="Too many unknown company codes. Try again in 10 minutes.")
    slug = (code or "").strip().lower()
    tenant = tenancy.registry().by_slug(slug) if SLUG_RE.match(slug) else None
    host = tenant.primary_host if tenant else None
    if tenant is None or tenant.status not in DISCOVERABLE or not host:
        _count_failure(caller)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND)
    api = settings.DISCOVERY_API_URL.format(host=host).rstrip("/")
    return {"code": tenant.slug, "name": tenant.name, "api_base_url": api, "logo_url": f"{api}/site/logo"}
