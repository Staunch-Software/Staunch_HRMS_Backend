"""Serve indexable careers pages using the same React bundle for each company."""
import argparse
import json
import re
import secrets
import subprocess
from datetime import timedelta
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from app.core import tenancy
from app.core.config import settings
from app.core.db import SessionLocal
from app.recruitment.cli import add_customer_argument, customer_context
from .api import Db
from .careers import jobs
from .common import finish, found, lock_company, log, now, require, utc
from .models import RecruitmentTenant
from .records import CompanySettings

pages = APIRouter(tags=["careers"])


def resolve(db, host, slug):
    company = found(db.scalar(select(RecruitmentTenant).where(
        RecruitmentTenant.slug == slug, RecruitmentTenant.enabled.is_(True))))
    config = found(db.get(CompanySettings, company.id))
    require(config.active, "Site unavailable.", 404)
    if tenancy.is_multi_tenant():
        # The tenant middleware routes only this customer's verified host
        # names here. A host bound to another careers site stays refused.
        binding = db.scalar(select(CompanySettings).where(CompanySettings.domain == host))
        require(host and (binding is None or binding.tenant_id == company.id), "Site unavailable.", 404)
        return "https://" + host
    default = settings.APP_BASE_URL.rstrip("/")
    if host == urlsplit(default).hostname:
        return default
    require(host and host == config.domain and config.verified_until and utc(config.verified_until) > now(),
            "Unverified careers domain.", 404)
    return "https://" + host


def web_index(host):
    """The candidate build on a customer's careers host, the HR build elsewhere."""
    tenant = tenancy.current_tenant() if tenancy.is_multi_tenant() else None
    if tenant is not None and host in tenant.careers_hosts:
        return settings.RECRUITMENT_CANDIDATE_WEB_INDEX
    return settings.RECRUITMENT_WEB_INDEX


@pages.get("/careers/{slug}/sitemap.xml")
def sitemap(slug: str, request: Request, db: Db):
    home = resolve(db, request.url.hostname, slug) + "/careers/" + slug
    urls = [home] + [home + "/" + j["slug"] for j in jobs(slug, db)["items"]]
    content = "".join("<url><loc>" + escape(url) + "</loc></url>" for url in urls)
    return Response('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + content + "</urlset>",
                    media_type="application/xml", headers={"Cache-Control":"no-store"})


@pages.get("/careers/{slug}", response_class=HTMLResponse)
@pages.get("/careers/{slug}/{job_slug}", response_class=HTMLResponse)
def render(slug: str, request: Request, db: Db, job_slug: str | None = None):
    home = resolve(db, request.url.hostname, slug) + "/careers/" + slug
    site = jobs(slug, db, job_slug)
    company = site["company"]
    index = Path(web_index(request.url.hostname))
    require(index.is_file(), "Careers build is unavailable.", 503)
    template = index.read_text(encoding="utf-8")
    canonical = home
    content = "<h1>Careers at " + escape(company) + "</h1>"
    title = "Careers at " + company
    description = site["introduction"]
    schema = ""
    if job_slug:
        job = site["items"][0]
        title = job["title"] + " | " + company
        canonical += "/" + job_slug
        description = job["description"]
        content = "<h1>" + escape(title) + "</h1><p>" + escape(description) + "</p>"
        data = {"@context":"https://schema.org", "@type":"JobPosting", "title":job["title"],
                "description":escape(description), "datePosted":job["posted"].isoformat(),
                "validThrough":job["deadline"].isoformat(), "url":canonical,
                "hiringOrganization":{"@type":"Organization","name":company},
                "jobLocation":{"@type":"Place","address":{"@type":"PostalAddress",
                     "addressLocality":job["city"],"addressCountry":job["country"]}}}
        schema = '<script data-job type="application/ld+json">' + json.dumps(data).replace("<", "\\u003c") + "</script>"
    else:
        for job in site["items"]:
            content += f'<p><a href="{escape(home + "/" + job["slug"])}">{escape(job["title"])}</a></p>'
    meta = (f'<title>{escape(title)}</title><link rel="canonical" href="{escape(canonical)}">'
            f'<meta name="description" content="{escape(description[:160])}">{schema}')
    template = re.sub(r'<title>.*?</title>|<meta name="description"[^>]*>', "", template, flags=re.S)
    return HTMLResponse(template.replace("</head>", meta + "</head>", 1).replace(
        '<div id="root"></div>', '<div id="root">' + content + "</div>", 1), headers={"Cache-Control":"no-store"})


def verify_txt(host, challenge):
    try:
        result = subprocess.run(["nslookup", "-type=TXT", "_staunch-careers." + host + "."],
                                capture_output=True, text=True, timeout=12, check=True)
        return '"' + challenge + '"' in result.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def main():
    parser = argparse.ArgumentParser(description="Configure a verified Recruitment domain at the trusted ingress.")
    parser.add_argument("slug")
    parser.add_argument("action", choices=["request", "verify", "remove"])
    parser.add_argument("--host")
    add_customer_argument(parser)
    args = parser.parse_args()
    with customer_context(parser, args), SessionLocal() as db:
        company = lock_company(db, db.scalar(select(RecruitmentTenant.id).where(RecruitmentTenant.slug == args.slug)))
        config = found(db.get(CompanySettings, company.id))
        if args.action == "request":
            host = (args.host or "").lower()
            if (len(host) > 253 or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
                    or host == urlsplit(settings.APP_BASE_URL).hostname):
                parser.error("Choose a dedicated customer hostname.")
            if db.scalar(select(CompanySettings.tenant_id).where(CompanySettings.domain == host,
                                                               CompanySettings.tenant_id != company.id)):
                parser.error("This host is already assigned.")
            config.domain, config.domain_nonce, config.verified_until = host, secrets.token_urlsafe(32), None
            print(f"_staunch-careers.{host} TXT {config.domain_nonce}")
        elif args.action == "verify":
            if not config.domain or not config.domain_nonce or not verify_txt(config.domain, config.domain_nonce):
                parser.error("No matching DNS TXT challenge. The hosted URL remains available.")
            config.verified_until = now() + timedelta(days=7)
        else:
            config.domain = config.domain_nonce = config.verified_until = None
        log(db, company.id, None, "domain", company.id, "DOMAIN_" + args.action.upper())
        finish(db)


if __name__ == "__main__":
    main()
