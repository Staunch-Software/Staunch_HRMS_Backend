"""Opt-in background jobs for installations without an external task runner."""
import logging

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import text

from app.core.config import settings
from .operations import run

logger = logging.getLogger(__name__)


def tick(daily=False):
    from app.core.db import SessionLocal
    # Worker commits use other sessions. The guard stays open for the full job
    # and is released on rollback, including after a process disconnect.
    with SessionLocal() as guard:
        if guard.get_bind().dialect.name == "postgresql":
            acquired = guard.scalar(text("SELECT pg_try_advisory_xact_lock(178623, :job)"),
                                    {"job": 2 if daily else 1})
            if not acquired:
                return
        try:
            run(maintenance=daily, deliveries=not daily)
        except Exception as exc:
            logger.error("Recruitment worker failed (%s)", type(exc).__name__)


def start():
    if not settings.RECRUITMENT_JOBS_ENABLED:
        return None
    scheduler = BackgroundScheduler(daemon=True, timezone="UTC")
    options = dict(max_instances=1, coalesce=True, misfire_grace_time=300)
    scheduler.add_job(tick, "interval", minutes=2, id="recruitment_delivery", **options)
    scheduler.add_job(tick, "cron", hour=0, minute=10, args=[True], id="recruitment_daily", **options)
    scheduler.start()
    return scheduler
