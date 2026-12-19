"""Multi mode: picks the customer from the request's Host header before any
route runs. Unknown host names get 404, suspended customers 403, customers
being set up or removed 503. A careers host (candidate portal) reaches only
the public API and the job pages; anything else there is 404. Single mode passes every request through."""
import logging

import anyio
from starlette.responses import JSONResponse

from app.core import tenancy

logger = logging.getLogger(__name__)

EXEMPT_PATHS = frozenset({"/health"})
# The provider console and the mobile app's company-code lookup serve no
# customer: their routes check their own host names (app/control).
EXEMPT_PREFIXES = ("/control-api/", "/api/discover/")


def _host(scope) -> str:
    for name, value in scope.get("headers") or ():
        if name == b"host":
            return value.decode("latin-1")
    server = scope.get("server")
    return server[0] if server else ""


class TenantMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path") or ""
        if scope["type"] not in ("http", "websocket") or not tenancy.is_multi_tenant() \
                or path in EXEMPT_PATHS or path.startswith(EXEMPT_PREFIXES):
            await self.app(scope, receive, send)
            return
        registry = tenancy.registry()
        try:
            if not registry.is_fresh():
                await anyio.to_thread.run_sync(registry.refresh)
            tenant = registry.by_host(_host(scope))
        except Exception:
            logger.exception("Customer lookup failed")
            await self._reject(scope, receive, send, 503, "Service temporarily unavailable.")
            return
        if tenant is None or (registry.is_careers_host(_host(scope)) and not tenancy.careers_path_allowed(path)):
            # A careers host serves only the candidate portal's public API.
            await self._reject(scope, receive, send, 404, "Unknown site.")
            return
        if tenant.status == tenancy.STATUS_SUSPENDED:
            await self._reject(scope, receive, send, 403, "This account is suspended. Contact Staunch support.")
            return
        if tenant.status != tenancy.STATUS_ACTIVE:
            await self._reject(scope, receive, send, 503, "This site is not available yet.")
            return
        from app.control.schema import is_behind

        if is_behind(tenant.schema_revision):
            await self._reject(scope, receive, send, 503, "This site is being upgraded. Try again in a few minutes.")
            return
        with tenancy.use_tenant(tenant):
            await self.app(scope, receive, send)

    @staticmethod
    async def _reject(scope, receive, send, status_code: int, detail: str) -> None:
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        await JSONResponse({"detail": detail}, status_code=status_code)(scope, receive, send)
