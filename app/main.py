from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core import tenancy
from app.recruitment.sites import pages as recruitment_pages
from app.core.config import settings
from app.core.db import dispose_tenant_engines
from app.core.security_headers import SecurityHeadersMiddleware
from app.control.console import console_router
from app.control.discovery import router as discovery_router
from app.core.tenant_middleware import TenantMiddleware
from app.services.attendance.scheduler import shutdown_scheduler, start_scheduler
from app.services.email.scheduler import shutdown_email_scheduler, start_email_scheduler
from app.services.leave.scheduler import shutdown_leave_scheduler, start_leave_scheduler
from app.recruitment.scheduler import shutdown as shutdown_recruitment_scheduler, start as start_recruitment_scheduler


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if tenancy.is_multi_tenant():
        # Fail at startup, not on the first request, when the control
        # database or the master key is missing or wrong.
        tenancy.registry().refresh()
    # No-op unless ATTENDANCE_SYNC_ENABLED / LEAVE_CREDIT_ENABLED (tests force both off).
    if settings.RUN_JOBS_IN_WEB:
        start_scheduler()
        start_leave_scheduler()
        start_email_scheduler()
        start_recruitment_scheduler()
    try:
        yield
    finally:
        shutdown_recruitment_scheduler()
        shutdown_email_scheduler()
        shutdown_leave_scheduler()
        shutdown_scheduler()
        dispose_tenant_engines()


app = FastAPI(title="Staunch Payroll API", version="0.1.0", lifespan=lifespan)

# Added first so it runs innermost: CORS and security headers still wrap its
# 404 / 403 answers for unknown or suspended customers.
app.add_middleware(TenantMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(SecurityHeadersMiddleware)

app.include_router(api_router, prefix=settings.API_V1_PREFIX)
app.include_router(recruitment_pages)
app.include_router(console_router)
app.include_router(discovery_router)


@app.get("/health")
def health():
    return {"status": "ok"}
