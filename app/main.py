from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.recruitment.sites import pages as recruitment_pages
from app.core.config import settings
from app.core.security_headers import SecurityHeadersMiddleware
from app.services.attendance.scheduler import shutdown_scheduler, start_scheduler
from app.services.email.scheduler import shutdown_email_scheduler, start_email_scheduler
from app.services.leave.scheduler import shutdown_leave_scheduler, start_leave_scheduler


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # No-op unless ATTENDANCE_SYNC_ENABLED / LEAVE_CREDIT_ENABLED (tests force both off).
    start_scheduler()
    start_leave_scheduler()
    start_email_scheduler()
    from app.recruitment.scheduler import start
    recruitment = None
    try:
        recruitment = start()
        yield
    finally:
        if recruitment is not None:
            recruitment.shutdown(wait=True)
        shutdown_email_scheduler()
        shutdown_leave_scheduler()
        shutdown_scheduler()


app = FastAPI(title="Staunch Payroll API", version="0.1.0", lifespan=lifespan)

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


@app.get("/health")
def health():
    return {"status": "ok"}
