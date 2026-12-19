"""Control database commands. Run from backend/:

    python -m app.control.cli generate-master-key
    python -m app.control.cli add-tenant --slug staunch --name "Staunch Technologies" \
        --host staunch.staunchhrms.com --host hr.staunchtec.com --use-current-key --env-integrations
    python -m app.control.cli add-domain --slug staunch --host hr.example.com
    python -m app.control.cli set-status --slug acme --status Suspended
    python -m app.control.cli rotate-key --slug acme
    python -m app.control.cli list
    python -m app.control.cli provision --slug acme --name "Acme Pvt Ltd" [--host hr.acme.com]
    python -m app.control.cli request-deletion --slug acme
    python -m app.control.cli deprovision --slug acme --confirm acme
    python -m app.control.cli migrate-all [--canary staunch] [--backup]
    python -m app.control.cli backup [--slug acme] [--dir D:/backups]
    python -m app.control.cli restore --slug acme --file <backup> [--target-url ...]
    python -m app.control.cli jobs [--slug acme]
    python -m app.control.cli create-console-user --username ravi --name "Ravi K" --role Owner

The database URL is asked for at a hidden prompt when --database-url is not
given, so the password never lands in shell history. Running servers pick up
changes within TENANT_CACHE_SECONDS. No secret is ever printed except the
new master key from generate-master-key and the first HR login's temporary
password from provision and of a new console login (each shown once).
"""
import argparse
import getpass
import sys

from sqlalchemy import select

from app.core.config import settings
from app.core.tenancy import DOMAIN_APP, DOMAIN_CAREERS, STATUS_ACTIVE, STATUSES, TenancyError


def _session():
    from app.control.db import control_session

    return control_session()


def cmd_generate_master_key(_args) -> None:
    from app.control.sealing import new_key

    print(new_key())
    print("Set TENANCY_MASTER_KEY=<this key> in backend/.env and keep an offline copy in two places. "
          "Without it no customer database can be opened.", file=sys.stderr)


def cmd_add_tenant(args) -> None:
    from app.control import service

    database_url = args.database_url or getpass.getpass("Database URL for this customer (hidden): ")
    data_keys = None
    if args.use_current_key:
        data_keys = [k for k in (settings.FIELD_ENCRYPTION_KEY or "").split(",") if k.strip()]
        if not data_keys:
            raise TenancyError("--use-current-key needs FIELD_ENCRYPTION_KEY to be set.")
    with _session() as session:
        tenant = service.add_tenant(session, slug=args.slug, name=args.name, database_url=database_url,
                                    hosts=args.host or [], data_keys=data_keys,
                                    env_integrations=args.env_integrations, status=args.status)
        session.commit()
        print(f"Added customer {tenant.slug} ({tenant.status}), hosts: "
              f"{', '.join(d.host for d in tenant.domains) or 'none'}, "
              f"data key: {'existing FIELD_ENCRYPTION_KEY' if data_keys else 'new'}.")
        from app.control.schema import read_revision

        tenant.schema_revision = read_revision(database_url.strip())
        session.commit()
        print(f"Schema revision: {tenant.schema_revision or 'not readable yet'}.")


def cmd_add_domain(args) -> None:
    from app.control import service

    with _session() as session:
        kind = DOMAIN_CAREERS if args.careers else DOMAIN_APP
        domain = service.add_domain(session, args.slug, args.host, primary=args.primary, kind=kind)
        session.commit()
        label = " (primary)" if domain.is_primary else " (careers site)" if domain.kind == DOMAIN_CAREERS else ""
        print(f"Added {domain.host} to {args.slug}{label}.")


def cmd_set_status(args) -> None:
    from app.control import service

    with _session() as session:
        tenant = service.set_status(session, args.slug, args.status)
        session.commit()
        print(f"{tenant.slug} is now {tenant.status}.")


def cmd_rotate_key(args) -> None:
    from app.control import service

    with _session() as session:
        key = service.rotate_key(session, args.slug)
        session.commit()
        print(f"New primary data key for {args.slug} (position {key.position}). Restart is not needed.")


def cmd_list(_args) -> None:
    from app.control.models import ControlTenant

    with _session() as session:
        rows = session.scalars(select(ControlTenant).order_by(ControlTenant.slug)).all()
        if not rows:
            print("No customers yet.")
        for row in rows:
            hosts = ", ".join(("*" if d.is_primary else "") + d.host for d in row.domains) or "-"
            flag = " [.env integrations]" if row.env_integrations else ""
            print(f"{row.slug:<20} {row.status:<13} keys={len(row.keys)} hosts={hosts}{flag}  {row.name}")


def cmd_provision(args) -> None:
    from app.control.provision import provision

    result = provision(args.slug, args.name, extra_hosts=args.host or [], hr_username=args.hr_username)
    print(f"Customer {result.slug} is Active at: {', '.join(result.hosts)}")
    print(f"First HR login: {result.hr_username}")
    print(f"Temporary password (shown once, must be changed at first sign-in): {result.temporary_password}")


def cmd_request_deletion(args) -> None:
    from app.control.provision import request_deletion

    if args.confirm != args.slug:
        raise TenancyError("Type the customer code again with --confirm to request deletion.")
    due = request_deletion(args.slug)
    print(f"{args.slug} is now Deleting: logins and jobs are stopped. Export its data now; "
          f"its database can be dropped from {due:%Y-%m-%d}.")


def cmd_deprovision(args) -> None:
    from app.control.provision import deprovision

    if args.confirm != args.slug:
        raise TenancyError("Type the customer code again with --confirm to drop its database.")
    deprovision(args.slug, ignore_grace=args.ignore_grace_period)
    print(f"Dropped {args.slug}: database, login role, host names and data keys are gone.")


def cmd_migrate_all(args) -> None:
    from pathlib import Path

    from app.control.backup import backup_customer
    from app.control.migrate_all import migrate_all, report

    backup = None
    if args.backup:
        folder_name = args.backup_dir or settings.BACKUP_DIR.strip()
        if not folder_name:
            raise TenancyError("--backup needs BACKUP_DIR or --backup-dir.")
        folder = Path(folder_name)
        backup = lambda tenant: backup_customer(tenant, folder)  # noqa: E731
    results = migrate_all(canary=args.canary, concurrency=args.concurrency, backup=backup)
    print(report(results))
    if any(r.ok is not True for r in results):
        raise SystemExit(1)


def cmd_backup(args) -> None:
    from app.control.backup import backup_all

    results = backup_all(args.dir, only=args.slug)
    failed = False
    for slug, value in results.items():
        failed = failed or isinstance(value, Exception)
        print(f"{slug:<20} {'FAILED: ' + str(value) if isinstance(value, Exception) else value}")
    if failed:
        raise SystemExit(1)


def cmd_restore(args) -> None:
    from app.control.backup import restore

    target = args.target_url or getpass.getpass("Database URL to restore into (must be empty, hidden): ")
    restore(args.file, args.slug, target)
    print(f"Restored {args.file} for {args.slug}.")


def cmd_jobs(args) -> None:
    from app.control.models import ControlJobRun

    with _session() as session:
        query = select(ControlJobRun).order_by(ControlJobRun.id.desc()).limit(args.limit)
        if args.slug:
            query = query.where(ControlJobRun.tenant_slug == args.slug)
        for run in session.scalars(query):
            took = (run.finished_at - run.started_at).total_seconds() if run.finished_at else 0
            print(f"{run.started_at:%Y-%m-%d %H:%M} {run.tenant_slug:<16} {run.job:<28} {run.status:<10} "
                  f"{took:6.1f}s {run.error or ''}".rstrip())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.control.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("generate-master-key").set_defaults(func=cmd_generate_master_key)

    add = sub.add_parser("add-tenant")
    add.add_argument("--slug", required=True)
    add.add_argument("--name", required=True)
    add.add_argument("--host", action="append", help="Repeat for more host names; the first is primary.")
    add.add_argument("--database-url")
    add.add_argument("--use-current-key", action="store_true",
                     help="Use FIELD_ENCRYPTION_KEY from .env as this customer's data key (existing database).")
    add.add_argument("--env-integrations", action="store_true",
                     help="This customer uses the ICICI / Matrix / Outlook settings in .env.")
    add.add_argument("--status", default=STATUS_ACTIVE, choices=STATUSES)
    add.set_defaults(func=cmd_add_tenant)

    domain = sub.add_parser("add-domain")
    domain.add_argument("--slug", required=True)
    domain.add_argument("--host", required=True)
    domain.add_argument("--primary", action="store_true")
    domain.add_argument("--careers", action="store_true",
                        help="A candidate portal host: serves only careers and pre-joining.")
    domain.set_defaults(func=cmd_add_domain)

    status = sub.add_parser("set-status")
    status.add_argument("--slug", required=True)
    status.add_argument("--status", required=True, choices=STATUSES)
    status.set_defaults(func=cmd_set_status)

    rotate = sub.add_parser("rotate-key")
    rotate.add_argument("--slug", required=True)
    rotate.set_defaults(func=cmd_rotate_key)

    sub.add_parser("list").set_defaults(func=cmd_list)

    prov = sub.add_parser("provision", help="Create a new customer: database, migrations, seed, first HR login.")
    prov.add_argument("--slug", required=True)
    prov.add_argument("--name", required=True)
    prov.add_argument("--host", action="append", help="Extra host names besides <slug>.<TENANT_BASE_DOMAIN>.")
    prov.add_argument("--hr-username", default="hr.admin")
    prov.set_defaults(func=cmd_provision)

    req = sub.add_parser("request-deletion")
    req.add_argument("--slug", required=True)
    req.add_argument("--confirm", required=True)
    req.set_defaults(func=cmd_request_deletion)

    drop = sub.add_parser("deprovision")
    drop.add_argument("--slug", required=True)
    drop.add_argument("--confirm", required=True)
    drop.add_argument("--ignore-grace-period", action="store_true")
    drop.set_defaults(func=cmd_deprovision)

    mig = sub.add_parser("migrate-all")
    mig.add_argument("--canary")
    mig.add_argument("--concurrency", type=int, default=4)
    mig.add_argument("--backup", action="store_true", help="Back up each database just before migrating it.")
    mig.add_argument("--backup-dir")
    mig.set_defaults(func=cmd_migrate_all)

    bak = sub.add_parser("backup")
    bak.add_argument("--slug")
    bak.add_argument("--dir")
    bak.set_defaults(func=cmd_backup)

    res = sub.add_parser("restore")
    res.add_argument("--slug", required=True)
    res.add_argument("--file", required=True)
    res.add_argument("--target-url")
    res.set_defaults(func=cmd_restore)

    jobs = sub.add_parser("jobs")
    jobs.add_argument("--slug")
    jobs.add_argument("--limit", type=int, default=30)
    jobs.set_defaults(func=cmd_jobs)

    console = sub.add_parser("create-console-user",
                             help="A provider console login; it sets up two-factor at first sign-in.")
    console.add_argument("--username", required=True)
    console.add_argument("--name", required=True)
    console.add_argument("--role", default="Owner", choices=["Owner", "Support", "Billing"])
    console.set_defaults(func=cmd_create_console_user)
    return parser


def cmd_create_console_user(args) -> None:
    from app.control.console.security import ROLES
    from app.control.models import ProviderUser
    from app.core.security import generate_temporary_password, hash_password

    username = args.username.strip().lower()
    if args.role not in ROLES or not username or " " in username:
        raise TenancyError("Give a username without spaces and a role: Owner, Support or Billing.")
    password = generate_temporary_password(14)
    with _session() as session:
        if session.scalar(select(ProviderUser.id).where(ProviderUser.username == username)) is not None:
            raise TenancyError(f"Console login '{username}' already exists.")
        session.add(ProviderUser(username=username, display_name=args.name.strip(), role=args.role,
                                 hashed_password=hash_password(password), must_change_password=True))
        session.commit()
    print(f"Console login {username} ({args.role}) created.")
    print(f"Temporary password (shown once): {password}")
    print("At first sign-in they choose a new password and set up an authenticator app.")


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except TenancyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
