"""In-process email jobs (APScheduler BackgroundScheduler), started from the
FastAPI lifespan when EMAIL_JOBS_ENABLED is true (tests force it off).
Every minute: send queued email, then run the daily reminder / HR summary
when its time (Settings > Email) has come."""
import logging
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.core.config import settings

logger = logging.getLogger(__name__)

JOB_ID = "email_tick"
INTERVAL_SECONDS = 60

_scheduler: Optional[BackgroundScheduler] = None


def run_tick() -> None:
    from app.core.db import SessionLocal
    from app.services.email.daily import run_due
    from app.services.email.outbox import send_pending

    db = SessionLocal()
    try:
        try:
            result = run_due(db)
            if any(v is not None for v in result.values()):
                logger.info("Daily emails queued: %s", result)
        except Exception:
            db.rollback()
            logger.exception("Daily email job crashed")
        try:
            stats = send_pending(db)
            if any(stats.values()):
                logger.info("Email outbox: %s", stats)
        except Exception:
            db.rollback()
            logger.exception("Email outbox job crashed")
    finally:
        db.close()


def run_tick_all_customers() -> None:
    from app.core.jobs import run_for_customers

    run_for_customers("email_tick", run_tick)


def start_email_scheduler() -> Optional[BackgroundScheduler]:
    global _scheduler
    if not settings.EMAIL_JOBS_ENABLED or _scheduler is not None:
        return _scheduler
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(run_tick_all_customers, IntervalTrigger(seconds=INTERVAL_SECONDS), id=JOB_ID, replace_existing=True,
                      max_instances=1, coalesce=True, misfire_grace_time=INTERVAL_SECONDS)
    scheduler.start()
    _scheduler = scheduler
    logger.info("Email jobs scheduled every %s seconds", INTERVAL_SECONDS)
    return scheduler


def shutdown_email_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
