"""In-process daily attendance sync (APScheduler BackgroundScheduler).

Started from the FastAPI lifespan only when ATTENDANCE_SYNC_ENABLED is true.
Runs at ATTENDANCE_SYNC_TIME (HH:MM, server local time) and syncs
today - ATTENDANCE_SYNC_LOOKBACK_DAYS .. today. A one-shot catch-up runs
STARTUP_DELAY_SECONDS after start when the sync has fallen behind (nights the
server was down), see app.services.attendance.coverage.
"""
import logging
from datetime import date, datetime, timedelta
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from app.core.config import settings

logger = logging.getLogger(__name__)

JOB_ID = "attendance_daily_sync"
STARTUP_JOB_ID = "attendance_startup_catchup"
STARTUP_DELAY_SECONDS = 30

_scheduler: Optional[BackgroundScheduler] = None


def parse_sync_time(value: str) -> tuple[int, int]:
    try:
        hour_str, minute_str = value.strip().split(":")
        hour, minute = int(hour_str), int(minute_str)
    except ValueError as exc:
        raise ValueError(f"ATTENDANCE_SYNC_TIME must be HH:MM, got {value!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"ATTENDANCE_SYNC_TIME out of range: {value!r}")
    return hour, minute


def run_scheduled_sync() -> None:
    from app.core.db import SessionLocal
    from app.services.attendance.sync import sync_attendance

    today = date.today()
    date_from = today - timedelta(days=max(settings.ATTENDANCE_SYNC_LOOKBACK_DAYS, 0))
    db = SessionLocal()
    try:
        run = sync_attendance(db, date_from, today, triggered_by="scheduler")
        logger.info(
            "Scheduled attendance sync %s: %s (fetched=%s new=%s days=%s)",
            run.id, run.status, run.records_fetched, run.records_new, run.days_recomputed,
        )
    except Exception:
        logger.exception("Scheduled attendance sync crashed")
    finally:
        db.close()


def run_startup_catchup() -> None:
    from app.core.db import SessionLocal
    from app.services.attendance.coverage import catch_up, coverage_status

    db = SessionLocal()
    try:
        status = coverage_status(db)
        if not status.stale:
            logger.info("Attendance sync is current (covered through %s); no catch-up", status.covered_through)
            return
        runs = catch_up(db, triggered_by="startup")
        for run in runs:
            logger.info(
                "Startup attendance catch-up %s %s..%s: %s (fetched=%s new=%s days=%s)",
                run.id, run.date_from, run.date_to, run.status, run.records_fetched, run.records_new,
                run.days_recomputed,
            )
    except Exception:
        logger.exception("Startup attendance catch-up crashed")
    finally:
        db.close()


def _for_matrix_customers(job, name: str) -> None:
    """Runs the job for every customer whose Matrix login is configured."""
    from app.core.jobs import SKIPPED, run_for_customers
    from app.core.tenancy import integration_settings

    def guarded():
        from app.core.db import SessionLocal

        with SessionLocal() as db:
            configured = bool(integration_settings(db).MATRIX_API_USERNAME)
        return job() if configured else SKIPPED

    run_for_customers(name, guarded)


def run_scheduled_sync_all_customers() -> None:
    _for_matrix_customers(run_scheduled_sync, "attendance_daily_sync")


def run_startup_catchup_all_customers() -> None:
    _for_matrix_customers(run_startup_catchup, "attendance_startup_catchup")


def start_scheduler() -> Optional[BackgroundScheduler]:
    global _scheduler
    if not settings.ATTENDANCE_SYNC_ENABLED or _scheduler is not None:
        return _scheduler
    hour, minute = parse_sync_time(settings.ATTENDANCE_SYNC_TIME)
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(
        run_scheduled_sync_all_customers,
        CronTrigger(hour=hour, minute=minute),
        id=JOB_ID,
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        run_startup_catchup_all_customers,
        DateTrigger(run_date=datetime.now() + timedelta(seconds=STARTUP_DELAY_SECONDS)),
        id=STARTUP_JOB_ID,
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    scheduler.start()
    _scheduler = scheduler
    logger.info("Attendance sync scheduled daily at %02d:%02d (lookback %s day(s))",
                hour, minute, settings.ATTENDANCE_SYNC_LOOKBACK_DAYS)
    return scheduler


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
