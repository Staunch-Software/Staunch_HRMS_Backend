"""Report configuration problems without printing secrets or sending mail."""
import argparse
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from sqlalchemy import select, text

from app.core.config import settings
from app.core import tenancy
from app.core.db import SessionLocal
from app.recruitment.cli import add_customer_argument, customer_context
from app.models.email import SECURITY_SSL, SECURITY_STARTTLS
from app.models.org import WorkLocation
from app.models.pay_group import PayGroup
from app.services.email.settings import can_send, email_settings
from .common import company_config, now, utc
from .files import scan
from .models import RecruitmentTenant
from .records import CompanySettings


def checks(db, slug, *, external_jobs=False):
    origin = urlsplit(settings.APP_BASE_URL)
    if tenancy.is_multi_tenant():
        # Links use the customer's own host name; keys come from the control database.
        origin = urlsplit("https://" + (tenancy.require_tenant().primary_host or ""))
    yield "HTTPS application origin", bool(origin.scheme == "https" and origin.hostname and not origin.username
                                            and not origin.password and not origin.query and not origin.fragment
                                            and origin.path in ("", "/"))
    yield "Production signing key configured", len(settings.JWT_SECRET_KEY) >= 32
    try:
        from .common import lookup_secret
        key = lookup_secret()
        Fernet(key.encode("ascii"))
        valid_key = key != "c3RhdW5jaC1ocm1zLXRlc3Qta2V5LW5vdC00LXByb2Q="
    except (TypeError, ValueError, RuntimeError):
        valid_key = False
    yield "Field key configured and distinct from the fixture key", valid_key
    index = Path(settings.RECRUITMENT_WEB_INDEX)
    yield "Built careers index", index.is_file() and '<div id="root">' in index.read_text(encoding="utf-8")
    if tenancy.is_multi_tenant() and tenancy.require_tenant().careers_hosts:
        index = Path(settings.RECRUITMENT_CANDIDATE_WEB_INDEX)
        yield "Built candidate portal index", index.is_file() and '<div id="root">' in index.read_text(encoding="utf-8")
    yield "Production database engine", db.get_bind().dialect.name == "postgresql"
    yield "Recruitment worker configured once", bool(settings.RECRUITMENT_JOBS_ENABLED) != external_jobs
    yield "Mail worker enabled", bool(settings.EMAIL_JOBS_ENABLED)
    smtp = email_settings(db)
    yield "SMTP enabled with transport encryption", can_send(smtp) and smtp.security in (SECURITY_SSL, SECURITY_STARTTLS)
    yield "Scanner answers a harmless INSTREAM request", scan(b"Recruitment preflight") == "CLEAN"
    tenant = db.scalar(select(RecruitmentTenant).where(RecruitmentTenant.slug == slug, RecruitmentTenant.enabled.is_(True)))
    yield "Recruitment company enabled", bool(tenant)
    if not tenant:
        return
    row = db.get(CompanySettings, tenant.id)
    prefs = company_config(db, tenant.id)
    yield "Active careers site with notice", bool(row and row.active and prefs.privacy.strip())
    if row and row.domain:
        yield "Custom domain verification current", bool(row.verified_until and utc(row.verified_until) > now())
    groups = db.scalars(select(PayGroup).where(PayGroup.id.in_(prefs.pay_groups), PayGroup.is_active.is_(True))).all()
    yield "Active formula pay groups", bool(groups and len(groups) == len(prefs.pay_groups)
                                              and all(g.definition for g in groups))
    locations = db.scalars(select(WorkLocation.id).where(WorkLocation.id.in_(prefs.locations),
                                                         WorkLocation.status == "Active")).all()
    yield "Active work locations", bool(locations and len(locations) == len(prefs.locations))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug")
    parser.add_argument("--external-jobs", action="store_true",
                        help="An external scheduler runs the Recruitment worker.")
    add_customer_argument(parser)
    args = parser.parse_args()
    failed = False
    try:
        with customer_context(parser, args), SessionLocal() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION READ ONLY"))
            for label, ok in checks(db, args.slug, external_jobs=args.external_jobs):
                print("PASS" if ok else "CHECK", label)
                failed |= not ok
    except Exception as exc:
        print("CHECK configuration and migrations", type(exc).__name__)
        return 2
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
