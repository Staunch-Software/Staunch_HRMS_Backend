"""Recruitment background jobs: queued candidate email and file rescans every
two minutes, daily maintenance at 00:10 UTC. In multi mode each job runs once
per customer that has Recruitment switched on (app.core.jobs)."""
import logging
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import text

from app.core import tenancy
from app.core.config import settings
from .operations import run

logger = logging.getLogger(__name__)
_scheduler: Optional[BackgroundScheduler] = None


def tick(daily=False):
    """One run for the customer in context."""
    from app.core.db import SessionLocal
    from app.core.jobs import SKIPPED
    if not tenancy.module_enabled("recruitment"):
        return SKIPPED
    # Worker commits use other sessions. The guard stays open for the full job
    # and is released on rollback, including after a process disconnect.
    with SessionLocal() as guard:
        if guard.get_bind().dialect.name == "postgresql":
            acquired = guard.scalar(text("SELECT pg_try_advisory_xact_lock(178623, :job)"),
                                    {"job": 2 if daily else 1})
            if not acquired:
                return SKIPPED
        # Errors reach app.core.jobs, which logs them and records a Failed run.
        run(maintenance=daily, deliveries=not daily)
    return None


def tick_all_customers(daily=False):
    from app.core.jobs import run_for_customers
    run_for_customers("recruitment_daily" if daily else "recruitment_delivery", lambda: tick(daily))


def start():
    global _scheduler
    if not settings.RECRUITMENT_JOBS_ENABLED:
        return None
    if _scheduler is not None and _scheduler.running:
        return _scheduler
    scheduler = BackgroundScheduler(daemon=True, timezone="UTC")
    options = dict(max_instances=1, coalesce=True, misfire_grace_time=300)
    scheduler.add_job(tick_all_customers, "interval", minutes=2, id="recruitment_delivery", **options)
    scheduler.add_job(tick_all_customers, "cron", hour=0, minute=10, args=[True], id="recruitment_daily", **options)
    scheduler.start()
    _scheduler = scheduler
    logger.info("Recruitment jobs scheduled")
    return scheduler


def shutdown():
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=True)
    _scheduler = None
