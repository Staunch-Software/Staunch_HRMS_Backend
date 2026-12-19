"""Background worker service: runs the scheduled jobs (attendance sync, email,
recruitment, monthly leave credit) for every customer, outside the web process.

    python -m app.worker

Run it as its own systemd service (hrms-worker) and set RUN_JOBS_IN_WEB=false
for the web service. Starting a second worker by mistake is harmless: the
per-customer job lock lets only one run each job at a time.
"""
import logging
import signal
import threading

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.core import tenancy
from app.core.config import settings
from app.core.db import dispose_tenant_engines
from app.services.attendance.scheduler import parse_sync_time, shutdown_scheduler, start_scheduler
from app.services.email.scheduler import shutdown_email_scheduler, start_email_scheduler
from app.services.leave.scheduler import shutdown_leave_scheduler, start_leave_scheduler
from app.recruitment.scheduler import shutdown as shutdown_recruitment_scheduler, start as start_recruitment_scheduler

logger = logging.getLogger("app.worker")


def run_backups() -> None:
    from app.control.backup import backup_all

    results = backup_all()
    failed = [slug for slug, value in results.items() if isinstance(value, Exception)]
    logger.info("Nightly backup: %s done, failed: %s", len(results) - len(failed), ", ".join(failed) or "none")


def start_backup_scheduler():
    if not settings.BACKUP_DIR.strip():
        logger.info("BACKUP_DIR is blank; nightly backups are off")
        return None
    hour, minute = parse_sync_time(settings.BACKUP_TIME)
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(run_backups, CronTrigger(hour=hour, minute=minute), id="nightly_backup",
                      max_instances=1, coalesce=True, misfire_grace_time=6 * 3600)
    scheduler.start()
    logger.info("Nightly backups at %02d:%02d into %s", hour, minute, settings.BACKUP_DIR)
    return scheduler


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if tenancy.is_multi_tenant():
        tenancy.registry().refresh()
        logger.info("Worker started for %s active customer(s)", len(tenancy.active_tenants()))
    else:
        logger.info("Worker started (single company)")

    backups = start_backup_scheduler()
    started = [start_scheduler(), start_leave_scheduler(), start_email_scheduler(), start_recruitment_scheduler(), backups]
    if not any(started):
        logger.warning("Every job is switched off (ATTENDANCE_SYNC_ENABLED, LEAVE_CREDIT_ENABLED, "
                       "EMAIL_JOBS_ENABLED, RECRUITMENT_JOBS_ENABLED); nothing to run")

    stop = threading.Event()
    for name in ("SIGINT", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stop.set())
    try:
        while not stop.wait(3600):
            pass
    finally:
        if backups is not None:
            backups.shutdown(wait=False)
        shutdown_recruitment_scheduler()
        shutdown_email_scheduler()
        shutdown_leave_scheduler()
        shutdown_scheduler()
        dispose_tenant_engines()
        logger.info("Worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
