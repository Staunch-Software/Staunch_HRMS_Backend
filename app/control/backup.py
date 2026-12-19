"""Encrypted database backups, one file per customer per run.

    <BACKUP_DIR>/<customer>/<customer>-YYYYMMDD-HHMMSS.dump.enc
    <BACKUP_DIR>/_control/_control-YYYYMMDD-HHMMSS.dump.enc

A customer's dump is encrypted with that customer's own data keys, so
deleting the customer (which deletes its keys) also makes its old backups
unreadable. Postgres dumps use pg_dump's custom format without owners or
grants, so they restore into any database. Kept: the newest backup of each of
the last BACKUP_KEEP_DAILY days plus the first of each of the last
BACKUP_KEEP_MONTHLY months.
"""
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

from cryptography.fernet import Fernet, MultiFernet
from sqlalchemy.engine import make_url

from app.core import tenancy
from app.core.config import settings
from app.core.tenancy import Tenant, TenancyError

logger = logging.getLogger(__name__)

CONTROL_NAME = "_control"
SUFFIX = ".dump.enc"
STAMP_RE = re.compile(r"-(\d{8})-(\d{6})\.dump\.enc$")


def pg_tool(name: str) -> str:
    if settings.PG_BIN_DIR.strip():
        path = Path(settings.PG_BIN_DIR.strip()) / (name + (".exe" if os.name == "nt" else ""))
        if path.exists():
            return str(path)
    found = shutil.which(name)
    if not found:
        raise TenancyError(f"{name} was not found; install the PostgreSQL client tools or set PG_BIN_DIR.")
    return found


def _pg_env(url) -> dict:
    env = dict(os.environ)
    if url.password:
        env["PGPASSWORD"] = url.password
    return env


def _pg_args(url) -> list[str]:
    return ["-h", url.host or "localhost", "-p", str(url.port or 5432), "-U", url.username or "postgres"]


def dump_database(database_url: str, out_path: Path) -> None:
    if database_url.startswith("sqlite"):
        source = sqlite3.connect(make_url(database_url).database)
        target = sqlite3.connect(out_path)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        return
    url = make_url(database_url)
    command = [pg_tool("pg_dump"), *_pg_args(url), "-d", url.database, "-Fc", "--no-owner", "--no-privileges",
               "-f", str(out_path)]
    done = subprocess.run(command, env=_pg_env(url), capture_output=True, text=True)
    if done.returncode != 0:
        raise TenancyError(f"pg_dump failed: {done.stderr.strip()[-2000:]}")


def restore_database(dump_path: Path, database_url: str) -> None:
    if database_url.startswith("sqlite"):
        shutil.copyfile(dump_path, make_url(database_url).database)
        return
    url = make_url(database_url)
    command = [pg_tool("pg_restore"), *_pg_args(url), "-d", url.database, "--no-owner", "--no-privileges",
               "--exit-on-error", str(dump_path)]
    done = subprocess.run(command, env=_pg_env(url), capture_output=True, text=True)
    if done.returncode != 0:
        raise TenancyError(f"pg_restore failed: {done.stderr.strip()[-2000:]}")


def _cipher(keys: Sequence[str]) -> MultiFernet:
    if not keys:
        raise TenancyError("No key is available to encrypt or decrypt this backup.")
    return MultiFernet([Fernet(k.encode("ascii")) for k in keys])


def tenant_keys(tenant: Tenant) -> tuple[str, ...]:
    if tenant.data_keys:
        return tenant.data_keys
    return tuple(k.strip() for k in (settings.FIELD_ENCRYPTION_KEY or "").split(",") if k.strip())


def control_keys() -> tuple[str, ...]:
    return tuple(k.strip() for k in (settings.TENANCY_MASTER_KEY or "").split(",") if k.strip())


def _stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _write_encrypted(database_url: str, keys: Sequence[str], folder: Path, name: str, now: datetime) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{name}-{_stamp(now)}{SUFFIX}"
    with tempfile.TemporaryDirectory(prefix="hrms-backup-") as scratch:
        plain = Path(scratch) / "db.dump"
        dump_database(database_url, plain)
        target.write_bytes(_cipher(keys).encrypt(plain.read_bytes()))
    return target


def upload(path: Path, root: Path) -> None:
    template = settings.BACKUP_UPLOAD_COMMAND.strip()
    if not template:
        return
    name = path.relative_to(root).as_posix()
    parts = shlex.split(template, posix=os.name != "nt")
    command = [part.replace("{file}", str(path)).replace("{name}", name) for part in parts]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode != 0:
        raise TenancyError(f"Upload of {name} failed: {(done.stderr or done.stdout).strip()[-1000:]}")


def _parse_stamp(path: Path) -> Optional[datetime]:
    match = STAMP_RE.search(path.name)
    if not match:
        return None
    return datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def prune(folder: Path, keep_daily: int, keep_monthly: int) -> list[Path]:
    """Deletes backups outside the retention rule; returns what was deleted."""
    dated = sorted(((p, when) for p in folder.glob(f"*{SUFFIX}") if (when := _parse_stamp(p)) is not None),
                   key=lambda item: item[1])
    keep: set[Path] = set()
    newest_per_day: dict = {}
    first_per_month: dict = {}
    for path, when in dated:
        newest_per_day[when.date()] = path
        first_per_month.setdefault((when.year, when.month), path)
    for day in sorted(newest_per_day)[-keep_daily:] if keep_daily > 0 else []:
        keep.add(newest_per_day[day])
    for month in sorted(first_per_month)[-keep_monthly:] if keep_monthly > 0 else []:
        keep.add(first_per_month[month])
    removed = [path for path, _ in dated if path not in keep]
    for path in removed:
        path.unlink(missing_ok=True)
    return removed


def backup_customer(tenant: Tenant, root: Path, now: Optional[datetime] = None) -> Path:
    now = now or datetime.now(timezone.utc)
    folder = root / tenant.slug
    path = _write_encrypted(tenant.database_url, tenant_keys(tenant), folder, tenant.slug, now)
    upload(path, root)
    prune(folder, settings.BACKUP_KEEP_DAILY, settings.BACKUP_KEEP_MONTHLY)
    return path


def backup_control(root: Path, now: Optional[datetime] = None) -> Path:
    now = now or datetime.now(timezone.utc)
    folder = root / CONTROL_NAME
    path = _write_encrypted(settings.CONTROL_DATABASE_URL, control_keys(), folder, CONTROL_NAME, now)
    upload(path, root)
    prune(folder, settings.BACKUP_KEEP_DAILY, settings.BACKUP_KEEP_MONTHLY)
    return path


def backup_all(root: Optional[Path] = None, only: Optional[str] = None) -> dict[str, object]:
    """{customer code: backup path or the exception}. Never stops at one failure."""
    folder = root or settings.BACKUP_DIR.strip()
    if not folder:
        raise TenancyError("Set BACKUP_DIR or pass a folder.")
    root = Path(folder)
    results: dict[str, object] = {}
    if tenancy.is_multi_tenant():
        tenants = [t for t in tenancy.registry().all() if t.status != tenancy.STATUS_PROVISIONING]
        if only:
            tenants = [t for t in tenants if t.slug == only]
        if not only:
            try:
                results[CONTROL_NAME] = backup_control(root)
            except Exception as exc:
                logger.exception("Control database backup failed")
                results[CONTROL_NAME] = exc
    else:
        tenants = [tenancy.default_tenant()]
    for tenant in tenants:
        try:
            results[tenant.slug] = backup_customer(tenant, root)
        except Exception as exc:
            logger.exception("Backup failed for %s", tenant.slug)
            results[tenant.slug] = exc
    return results


def decrypt_backup(path: Path, keys: Sequence[str]) -> bytes:
    from cryptography.fernet import InvalidToken

    try:
        return _cipher(keys).decrypt(path.read_bytes())
    except InvalidToken as exc:
        raise TenancyError("This backup cannot be decrypted with the customer's current keys.") from exc


def restore(path: Path, slug: str, target_url: str) -> None:
    """Restores one customer's backup into an empty database at target_url
    (a scratch database for a drill, or a fresh one after a loss)."""
    tenant = tenancy.get_tenant(slug)
    with tempfile.TemporaryDirectory(prefix="hrms-restore-") as scratch:
        plain = Path(scratch) / "db.dump"
        plain.write_bytes(decrypt_backup(Path(path), tenant_keys(tenant)))
        restore_database(plain, target_url)
