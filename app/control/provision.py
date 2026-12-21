"""Creates and removes customer databases.

provision() runs these steps in order and records progress in the control
database, so running it again after a failure continues from the failed step:

    1 database     role with a random password, database owned by it,
                   CONNECT revoked from everyone else
    2 migrate      alembic upgrade head on the new database
    3 seed         statutory masters, salary components, leave defaults,
                   placeholder bank account, company name
    4 first login  one HR login with a temporary password that must be
                   changed at first sign-in
    5 activate     status Active

Only these commands use PROVISIONING_DATABASE_URL; the running app connects
to each customer database as that customer's own role.
"""
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

from sqlalchemy.engine import make_url

from app.control import service
from app.control.db import control_session
from app.control.models import ControlTenant
from app.control.registry import get_registry
from app.control.schema import read_revision, run_alembic
from app.core import tenancy
from app.core.config import settings
from app.core.tenancy import (
    DOMAIN_CAREERS, STATUS_ACTIVE, STATUS_DELETING, STATUS_PROVISIONING, TenancyError,
)

logger = logging.getLogger(__name__)

STEP_DATABASE, STEP_MIGRATE, STEP_SEED, STEP_FIRST_LOGIN, STEP_ACTIVE = 1, 2, 3, 4, 5
STEP_NAMES = {STEP_DATABASE: "database", STEP_MIGRATE: "migrate", STEP_SEED: "seed",
              STEP_FIRST_LOGIN: "first login", STEP_ACTIVE: "activate"}
DEFAULT_HR_USERNAME = "hr.admin"


def database_name(slug: str) -> str:
    return "hrms_" + slug.replace("-", "_")


def _server_version(cur) -> int:
    cur.execute("SHOW server_version_num")
    return int(cur.fetchone()[0])


class PostgresAdmin:
    def __init__(self, url: str):
        self.url = make_url(url)

    def _connect(self, database: Optional[str] = None):
        import psycopg2

        conn = psycopg2.connect(host=self.url.host, port=self.url.port or 5432, user=self.url.username,
                                password=self.url.password, dbname=database or self.url.database or "postgres")
        conn.autocommit = True
        return conn

    def database_url(self, name: str, role: str, password: str) -> str:
        return self.url.set(drivername="postgresql+psycopg2", username=role, password=password,
                            database=name).render_as_string(hide_password=False)

    def create(self, name: str, role: str, password: str) -> None:
        from psycopg2 import sql

        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            verb = "ALTER" if cur.fetchone() else "CREATE"
            cur.execute(sql.SQL(verb + " ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role),
                                                                           sql.Literal(password)))
            self._grant_to_self(cur, role)
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
            if not cur.fetchone():
                cur.execute(sql.SQL("CREATE DATABASE {} OWNER {} ENCODING 'UTF8'").format(
                    sql.Identifier(name), sql.Identifier(role)))
        finally:
            conn.close()
        self._lock_public_schema(name, role)
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name)))
            cur.execute(sql.SQL("GRANT CONNECT, TEMPORARY ON DATABASE {} TO {}").format(
                sql.Identifier(name), sql.Identifier(role)))
        finally:
            conn.close()

    @staticmethod
    def _grant_to_self(cur, role: str) -> None:
        """A non-superuser provisioning login (CREATEROLE, CREATEDB) may only
        create a database owned by a role it can SET ROLE to (Postgres 16+),
        and only drop it with INHERIT. Superusers need nothing."""
        from psycopg2 import sql

        cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if cur.fetchone()[0]:
            return
        modern = _server_version(cur) >= 160000
        options = " AND m.set_option AND m.inherit_option" if modern else ""
        cur.execute("SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid "
                    "JOIN pg_roles u ON u.oid = m.member "
                    "WHERE r.rolname = %s AND u.rolname = current_user" + options, (role,))
        if cur.fetchone():
            return
        grant = "GRANT {} TO CURRENT_USER" + (" WITH SET TRUE, INHERIT TRUE" if modern else "")
        cur.execute(sql.SQL(grant).format(sql.Identifier(role)))

    def _lock_public_schema(self, name: str, role: str) -> None:
        """Postgres 15+ already gives the public schema to the database owner
        only; older servers let every login create tables there."""
        from psycopg2 import sql

        conn = self._connect(name)
        try:
            cur = conn.cursor()
            for statement in (sql.SQL("ALTER SCHEMA public OWNER TO {}").format(sql.Identifier(role)),
                              sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC")):
                try:
                    cur.execute(statement)
                except Exception as exc:
                    logger.warning("Could not run %s on %s: %s", statement.as_string(conn), name, exc)
        finally:
            conn.close()

    def drop(self, name: str, role: str) -> None:
        from psycopg2 import sql

        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
        finally:
            conn.close()


class SqliteAdmin:
    """Local trials: one SQLite file per customer in a folder."""

    def __init__(self, url: str):
        self.folder = Path(make_url(url).database or ".")

    def _path(self, name: str) -> Path:
        return self.folder / f"{name}.db"

    def database_url(self, name: str, role: str, password: str) -> str:
        return f"sqlite:///{self._path(name).resolve().as_posix()}"

    def create(self, name: str, role: str, password: str) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        self._path(name).touch(exist_ok=True)

    def drop(self, name: str, role: str) -> None:
        self._path(name).unlink(missing_ok=True)


def database_admin():
    url = (settings.PROVISIONING_DATABASE_URL or "").strip()
    if not url:
        raise TenancyError("PROVISIONING_DATABASE_URL is not set; it is needed to create or drop "
                           "customer databases.")
    return SqliteAdmin(url) if url.startswith("sqlite") else PostgresAdmin(url)


def migrate_customer(slug: str) -> None:
    ok, output = run_alembic(slug, "upgrade", "head")
    if not ok:
        raise TenancyError(f"Migration failed for {slug}:\n{output}")


def _clip(text: str, limit: int = 4000) -> str:
    """Keep the start (which step) and the end (the actual cause) of a long error."""
    if len(text) <= limit:
        return text
    return text[:400] + "\n...\n" + text[-(limit - 405):]


def seed_customer(db, company_name: str) -> None:
    from app.db.seed.leave_seed import seed_leave_defaults
    from app.db.seed.salary_components_seed import seed_salary_components
    from app.db.seed.seed_all import seed_company_bank_config
    from app.db.seed.statutory_seed import seed_statutory_all
    from app.services.payroll_settings import ensure_payslip_settings

    seed_salary_components(db)
    seed_statutory_all(db)
    seed_company_bank_config(db)
    seed_leave_defaults(db)
    ensure_payslip_settings(db).company_name = company_name
    db.commit()


def create_first_login(db, username: str) -> str:
    from app.core.security import generate_temporary_password, hash_password
    from app.models.user import ROLE_HR, AdminUser

    password = generate_temporary_password(12)
    user = db.query(AdminUser).filter(AdminUser.username == username).first()
    if user is None:
        user = AdminUser(username=username, role=ROLE_HR, is_active=True)
        db.add(user)
    user.hashed_password = hash_password(password)
    user.must_change_password = True
    db.commit()
    return password


@dataclass
class ProvisionResult:
    slug: str
    hosts: list[str]
    hr_username: str
    temporary_password: Optional[str]


def _update(slug: str, **values) -> None:
    with control_session() as session:
        row = service.get_tenant_row(session, slug)
        for key, value in values.items():
            setattr(row, key, value)
        session.commit()
    get_registry().invalidate()


def register_customer(slug: str, name: str, extra_hosts: Sequence[str] = ()) -> bool:
    """Step 0: the control row, in Provisioning. Returns False when the
    customer is already registered and still being set up (a resume)."""
    admin = database_admin()
    slug = service.validate_slug(slug)
    db_name = database_name(slug)
    with control_session() as session:
        row = session.query(ControlTenant).filter(ControlTenant.slug == slug).first()
        if row is not None:
            if row.status != STATUS_PROVISIONING:
                raise TenancyError(f"Customer '{slug}' already exists and is {row.status}.")
            return False
        hosts = list(extra_hosts)
        if settings.TENANT_BASE_DOMAIN.strip():
            hosts.insert(0, f"{slug}.{settings.TENANT_BASE_DOMAIN.strip().lower()}")
        if not hosts:
            raise TenancyError("Give a host name (--host) or set TENANT_BASE_DOMAIN.")
        url = admin.database_url(db_name, db_name, secrets.token_urlsafe(24))
        service.add_tenant(session, slug=slug, name=name, database_url=url, hosts=hosts,
                           status=STATUS_PROVISIONING)
        careers_base = settings.TENANT_CAREERS_BASE_DOMAIN.strip().lower()
        if careers_base:
            service.add_domain(session, slug, f"{slug}.{careers_base}", kind=DOMAIN_CAREERS)
        session.commit()
    get_registry().invalidate()
    return True


def provision(slug: str, name: str, extra_hosts: Sequence[str] = (), hr_username: str = DEFAULT_HR_USERNAME,
              migrate: Optional[Callable[[str], None]] = None) -> ProvisionResult:
    migrate = migrate or migrate_customer
    admin = database_admin()
    slug = service.validate_slug(slug)
    db_name = database_name(slug)
    register_customer(slug, name, extra_hosts)

    tenant = tenancy.get_tenant(slug)
    step = _current_step(slug)
    password = None
    try:
        if step < STEP_DATABASE:
            admin.create(db_name, db_name, make_url(tenant.database_url).password or "")
            step = _done(slug, STEP_DATABASE)
        if step < STEP_MIGRATE:
            migrate(slug)
            _update(slug, schema_revision=read_revision(tenant.database_url))
            step = _done(slug, STEP_MIGRATE)
        if step < STEP_SEED:
            with tenancy.tenant_session(slug) as db:
                seed_customer(db, name)
            step = _done(slug, STEP_SEED)
        # Also re-run when only activation failed: the temporary password is
        # shown once, so a re-run issues a fresh one.
        if step <= STEP_FIRST_LOGIN:
            with tenancy.tenant_session(slug) as db:
                password = create_first_login(db, hr_username)
            step = _done(slug, STEP_FIRST_LOGIN)
        _update(slug, status=STATUS_ACTIVE, provision_step=STEP_ACTIVE, last_error=None)
    except Exception as exc:
        failed = STEP_NAMES.get(step + 1, "unknown")
        _update(slug, last_error=_clip(f"Step '{failed}' failed: {type(exc).__name__}: {exc}"))
        raise
    tenant = tenancy.get_tenant(slug)
    return ProvisionResult(slug=slug, hosts=list(tenant.hosts), hr_username=hr_username,
                           temporary_password=password)


def _current_step(slug: str) -> int:
    with control_session() as session:
        return service.get_tenant_row(session, slug).provision_step or 0


def _done(slug: str, step: int) -> int:
    _update(slug, provision_step=step, last_error=None)
    return step


def request_deletion(slug: str) -> datetime:
    """Stops the customer (logins and jobs) and starts the grace period."""
    now = datetime.now(timezone.utc)
    _update(slug, status=STATUS_DELETING, deletion_requested_at=now)
    return now + timedelta(days=settings.TENANT_DELETION_GRACE_DAYS)


def deprovision(slug: str, *, ignore_grace: bool = False) -> None:
    """Drops the customer's database and role and deletes its control rows,
    including its data keys: copies of its data in old backups can then no
    longer be decrypted. Only for customers being set up or in Deleting."""
    from app.core.db import dispose_tenant_engines

    with control_session() as session:
        row = service.get_tenant_row(session, slug)
        if row.status not in (STATUS_PROVISIONING, STATUS_DELETING):
            raise TenancyError(f"Customer '{slug}' is {row.status}; request deletion first.")
        if row.status == STATUS_DELETING and not ignore_grace:
            requested = row.deletion_requested_at
            if requested is not None and requested.tzinfo is None:
                requested = requested.replace(tzinfo=timezone.utc)
            due = (requested or datetime.now(timezone.utc)) + timedelta(days=settings.TENANT_DELETION_GRACE_DAYS)
            if datetime.now(timezone.utc) < due:
                raise TenancyError(f"Customer '{slug}' can be deleted from {due:%Y-%m-%d}.")
        url = tenancy.get_tenant(slug).database_url
    dispose_tenant_engines(slug)
    admin = database_admin()
    parsed = make_url(url)
    db_name = Path(parsed.database).stem if url.startswith("sqlite") else parsed.database
    admin.drop(db_name, parsed.username or db_name)
    with control_session() as session:
        session.delete(service.get_tenant_row(session, slug))
        session.commit()
    get_registry().invalidate()
