"""SaaS phase 2: job runner, provisioning, release runner, backups, deletion
and per-customer integrations."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text

from app.control import backup as backup_module
from app.control import migrate_all as release
from app.control import provision as prov
from app.control import service
from app.control.db import control_session
from app.control.models import ControlJobRun, ControlTenant
from app.control.registry import get_registry
from app.control.schema import _script, code_head, is_behind, read_revision
from app.core import jobs, tenancy
from app.core.config import settings
from app.models import Base
from app.models.integration import BankIntegration, OutlookIntegration
from app.models.leave import LeaveType
from app.models.user import AdminUser
from app.services.payroll_settings import payslip_settings
from tests.saas_helpers import API, bearer, customers, login, site  # noqa: F401


def _previous_revision() -> str:
    down = _script().get_revision(code_head()).down_revision
    # A merge revision has several parents; any one of them is behind the head.
    return down[0] if isinstance(down, tuple) else down


def _stamp(database_url: str, revision: str) -> None:
    engine = create_engine(database_url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
        conn.execute(text("DELETE FROM alembic_version"))
        conn.execute(text("INSERT INTO alembic_version VALUES (:r)"), {"r": revision})
    engine.dispose()


def _fake_migrate(slug: str) -> None:
    url = tenancy.get_tenant(slug).database_url
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    _stamp(url, code_head())


# --- job runner ---------------------------------------------------------------

def test_jobs_run_per_customer_and_are_recorded(customers):
    def job():
        if tenancy.current_tenant().slug == "beta":
            raise ValueError("beta broke")
        return "ok"

    results = jobs.run_for_customers("demo_job", job)
    assert results["alpha"] == "ok" and isinstance(results["beta"], ValueError) and "gamma" not in results
    with control_session() as session:
        runs = {r.tenant_slug: r for r in session.scalars(select(ControlJobRun))}
    assert runs["alpha"].status == jobs.STATUS_SUCCEEDED
    assert runs["beta"].status == jobs.STATUS_FAILED and "beta broke" in runs["beta"].error


def test_a_job_already_running_for_a_customer_is_skipped(customers, monkeypatch):
    @contextmanager
    def busy(_name):
        yield False

    monkeypatch.setattr(jobs, "job_lock", busy)
    results = jobs.run_for_customers("demo_job", lambda: "ran")
    assert set(results.values()) == {jobs.SKIPPED}
    with control_session() as session:
        assert {r.status for r in session.scalars(select(ControlJobRun))} == {jobs.STATUS_SKIPPED}


# --- schema version check ------------------------------------------------------

def test_schema_behind_the_code_is_detected():
    assert not is_behind(None)
    assert not is_behind(code_head())
    assert is_behind(_previous_revision())
    assert not is_behind("revision_from_newer_code")


def test_a_customer_behind_the_code_gets_upgrading(customers):
    with control_session() as session:
        service.get_tenant_row(session, "alpha").schema_revision = _previous_revision()
        service.get_tenant_row(session, "beta").schema_revision = code_head()
        session.commit()
    with site("alpha") as client:
        response = login(client, "alpha")
        assert response.status_code == 503 and "upgraded" in response.json()["detail"]
    with site("beta") as client:
        assert login(client, "beta").status_code == 200


# --- provisioning and deletion -------------------------------------------------

@pytest.fixture()
def provisioning(customers, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROVISIONING_DATABASE_URL", f"sqlite:///{(tmp_path / 'dbs').as_posix()}")
    monkeypatch.setattr(settings, "TENANT_BASE_DOMAIN", "hrms.test")
    return tmp_path / "dbs"


def test_provisioning_creates_a_working_customer(provisioning):
    result = prov.provision("acme", "Acme Pvt Ltd", extra_hosts=["hr.acme.example"], migrate=_fake_migrate)
    assert result.hosts == ["acme.hrms.test", "hr.acme.example"]
    assert (provisioning / "hrms_acme.db").exists()
    tenant = tenancy.get_tenant("acme")
    assert tenant.status == tenancy.STATUS_ACTIVE and tenant.schema_revision == code_head()
    with tenancy.tenant_session("acme") as db:
        assert payslip_settings(db).company_name == "Acme Pvt Ltd"
        assert db.query(LeaveType).count() > 0
        assert db.query(AdminUser).filter(AdminUser.username == "admin").first() is None
        assert db.query(AdminUser).one().must_change_password is True
    with site("acme.hrms.test") as client:
        response = client.post(f"{API}/auth/login",
                               json={"username": "hr.admin", "password": result.temporary_password})
        assert response.status_code == 200, response.text


def test_failed_provisioning_resumes_from_the_failed_step(provisioning, monkeypatch):
    calls = []

    def flaky_seed(db, name):
        calls.append(name)
        if len(calls) == 1:
            raise RuntimeError("seed exploded")
        return original(db, name)

    original = prov.seed_customer
    monkeypatch.setattr(prov, "seed_customer", flaky_seed)
    migrations = []

    def counting_migrate(slug):
        migrations.append(slug)
        _fake_migrate(slug)

    with pytest.raises(RuntimeError):
        prov.provision("acme", "Acme Pvt Ltd", migrate=counting_migrate)
    with control_session() as session:
        row = service.get_tenant_row(session, "acme")
        assert row.status == tenancy.STATUS_PROVISIONING and "seed" in row.last_error
    with site("acme.hrms.test") as client:
        assert client.post(f"{API}/auth/login", json={"username": "x", "password": "y"}).status_code == 503

    prov.provision("acme", "Acme Pvt Ltd", migrate=counting_migrate)
    assert migrations == ["acme"]
    assert tenancy.get_tenant("acme").status == tenancy.STATUS_ACTIVE


def test_existing_customer_codes_are_not_provisioned_again(provisioning):
    with pytest.raises(tenancy.TenancyError, match="already exists"):
        prov.provision("alpha", "Alpha again", migrate=_fake_migrate)


def test_deletion_waits_for_the_grace_period_then_removes_everything(provisioning):
    prov.provision("acme", "Acme Pvt Ltd", migrate=_fake_migrate)
    with pytest.raises(tenancy.TenancyError, match="request deletion"):
        prov.deprovision("acme")
    due = prov.request_deletion("acme")
    assert due.date() == (datetime.now(timezone.utc) + timedelta(days=30)).date()
    with site("acme.hrms.test") as client:
        assert client.get(f"{API}/departments").status_code == 503
    with pytest.raises(tenancy.TenancyError, match="can be deleted from"):
        prov.deprovision("acme")
    prov.deprovision("acme", ignore_grace=True)
    assert not (provisioning / "hrms_acme.db").exists()
    with control_session() as session:
        assert session.scalar(select(ControlTenant).where(ControlTenant.slug == "acme")) is None
    with pytest.raises(tenancy.UnknownTenantError):
        tenancy.get_tenant("acme")


# --- release runner ------------------------------------------------------------

def test_release_runner_migrates_the_canary_first_and_records_revisions(customers):
    order = []

    def runner(slug):
        order.append(slug)
        _stamp(tenancy.get_tenant(slug).database_url, code_head())
        return True, "ok"

    results = release.migrate_all(concurrency=1, runner=runner)
    assert order[0] == "alpha" and sorted(order) == ["alpha", "beta", "gamma"]
    assert all(r.ok for r in results)
    assert {t.slug: t.schema_revision for t in get_registry().all()} == {s: code_head() for s in order}
    assert "Every customer is at head" in release.report(results)


def test_a_failed_canary_stops_the_release(customers):
    order = []

    def runner(slug):
        order.append(slug)
        return False, "boom: column already exists"

    results = release.migrate_all(canary="beta", runner=runner)
    assert order == ["beta"]
    assert [r.ok for r in results] == [False, None, None]
    with control_session() as session:
        assert "column already exists" in service.get_tenant_row(session, "beta").last_error
    assert "Stopped" in release.report(results)


def test_a_failure_after_the_canary_stops_new_migrations(customers):
    order = []

    def runner(slug):
        order.append(slug)
        return (slug != "beta"), "failed"

    results = release.migrate_all(concurrency=1, runner=runner)
    assert order == ["alpha", "beta"]
    assert {r.slug: r.ok for r in results} == {"alpha": True, "beta": False, "gamma": None}


# --- backups ---------------------------------------------------------------------

def test_backups_are_encrypted_with_the_customers_own_key(customers, tmp_path):
    with tenancy.tenant_session("alpha") as db:
        db.add(AdminUser(username="backup.marker", hashed_password="x"))
        db.commit()
    path = backup_module.backup_customer(tenancy.get_tenant("alpha"), tmp_path / "backups")
    assert path.parent.name == "alpha" and path.name.endswith(".dump.enc")
    assert not path.read_bytes().startswith(b"SQLite format")
    with pytest.raises(tenancy.TenancyError):
        backup_module.decrypt_backup(path, tenancy.get_tenant("beta").data_keys)

    target = tmp_path / "restored.db"
    backup_module.restore(path, "alpha", f"sqlite:///{target.as_posix()}")
    engine = create_engine(f"sqlite:///{target.as_posix()}")
    with engine.connect() as conn:
        assert "backup.marker" in [r[0] for r in conn.execute(text("SELECT username FROM admin_users"))]
    engine.dispose()


def test_backup_all_covers_the_control_database_and_every_customer(customers, tmp_path):
    results = backup_module.backup_all(tmp_path / "b")
    assert set(results) == {"_control", "alpha", "beta", "gamma"}
    assert all(isinstance(value, Path) for value in results.values())


def test_retention_keeps_recent_days_and_one_backup_per_month(tmp_path):
    folder = tmp_path / "acme"
    folder.mkdir()
    start = datetime(2026, 1, 1, 1, 30, tzinfo=timezone.utc)
    for day in range(120):
        for hour in (1, 13):
            when = start + timedelta(days=day, hours=hour - 1)
            (folder / f"acme-{when:%Y%m%d-%H%M%S}.dump.enc").write_bytes(b"x")
    backup_module.prune(folder, keep_daily=30, keep_monthly=12)
    kept = sorted(p.name for p in folder.iterdir())
    days = {name.split("-")[1] for name in kept}
    monthly = ["acme-20260101-013000.dump.enc", "acme-20260201-013000.dump.enc", "acme-20260301-013000.dump.enc",
               "acme-20260401-013000.dump.enc"]
    assert set(monthly) <= set(kept)
    # The last 30 days (1-30 April) keep their newest backup; 1 April also
    # keeps its first one as April's monthly copy.
    assert sum(1 for name in kept if name.endswith("133000.dump.enc")) == 30
    assert len(kept) == 30 + 4 and len(days) == 33


# --- per-customer integrations -------------------------------------------------

BANK = {"enabled": True, "corp_id": "CORP1", "user_id": "USER1", "aggr_id": "AGG1", "aggr_name": "Acme Aggr",
        "urn": "URN1", "api_key": "api-secret-123", "base_url": "https://apibankingonesandbox.icicibank.com"}


def test_integrations_page_keeps_secrets_write_only(client):
    page = client.get(f"{API}/settings/integrations").json()
    assert page["bank"]["enabled"] is False and page["server_defaults"] == {
        "bank": False, "attendance": False, "outlook": False}

    missing = client.put(f"{API}/settings/integrations/bank", json={"enabled": True, "corp_id": "C"})
    assert missing.status_code == 400 and "api_key" in missing.json()["detail"]

    saved = client.put(f"{API}/settings/integrations/bank", json=BANK)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["enabled"] and body["has_api_key"] and "api-secret-123" not in saved.text
    assert client.get(f"{API}/icici/config-status").json()["configured"] is True

    kept = client.put(f"{API}/settings/integrations/bank", json={**BANK, "api_key": None}).json()
    assert kept["has_api_key"] is True
    off = client.put(f"{API}/settings/integrations/bank", json={**BANK, "enabled": False, "api_key": None})
    assert off.json()["enabled"] is False
    assert client.get(f"{API}/icici/config-status").json()["configured"] is False


@pytest.mark.parametrize("url", ["http://apibankingonesandbox.icicibank.com", "https://evil.example.com",
                                 "https://10.0.0.5", "https://icicibank.com.evil.net"])
def test_bank_address_must_be_an_icici_https_host(client, url):
    response = client.put(f"{API}/settings/integrations/bank", json={**BANK, "base_url": url})
    assert response.status_code == 400


def test_callback_url_works_only_with_the_customers_new_token(client):
    issued = client.post(f"{API}/settings/integrations/bank/callback-token").json()["callback_url"]
    token = issued.rsplit("/", 1)[1]
    client.put(f"{API}/settings/integrations/bank", json=BANK)
    assert client.get(f"{API}/icici/callback/{token}").json() == {"status": "ok"}
    assert client.get(f"{API}/icici/callback/wrong-token").status_code == 404


def test_key_pair_generation_returns_only_the_public_certificate(client, db_session):
    first = client.post(f"{API}/settings/integrations/bank/keys", json={"common_name": "acme.hrms.test"})
    assert first.status_code == 200, first.text
    assert "BEGIN CERTIFICATE" in first.json()["certificate_pem"] and "PRIVATE" not in first.text
    assert client.post(f"{API}/settings/integrations/bank/keys", json={}).status_code == 409
    page = client.get(f"{API}/settings/integrations").json()["bank"]
    assert page["has_private_key"] and page["client_certificate"]["subject"].startswith("CN=acme.hrms.test")
    stored = db_session.query(BankIntegration).one()
    raw = db_session.execute(text("SELECT client_private_key_pem FROM bank_integrations")).scalar()
    assert stored.client_private_key_pem.startswith("-----BEGIN RSA PRIVATE KEY") and raw.startswith("enc:v1:")
    download = client.get(f"{API}/settings/integrations/bank/certificate")
    assert download.status_code == 200 and "BEGIN CERTIFICATE" in download.text


def test_attendance_and_outlook_need_their_credentials(client, db_session):
    assert client.put(f"{API}/settings/integrations/attendance",
                      json={"enabled": True, "base_url": "https://acme.matrixvyom.com/api", "username": "u"}
                      ).status_code == 400
    saved = client.put(f"{API}/settings/integrations/attendance",
                       json={"enabled": True, "base_url": "https://acme.matrixvyom.com/api", "username": "u",
                             "password": "p"})
    assert saved.json()["has_password"] is True
    outlook = client.put(f"{API}/settings/integrations/outlook",
                         json={"enabled": True, "directory_id": "d", "client_id": "c", "client_secret": "s"})
    assert outlook.status_code == 200 and "\"s\"" not in outlook.text
    merged = tenancy.integration_settings(db_session)
    assert merged.MATRIX_API_USERNAME == "u" and merged.MATRIX_API_BASE_URL == "https://acme.matrixvyom.com/api"
    assert merged.EMAIL_SMTP_AUTH_MODE == "OAUTH2" and merged.EMAIL_OAUTH_CLIENT_SECRET == "s"


def test_a_customer_uses_its_own_bank_settings_not_the_servers(customers):
    with tenancy.tenant_session("beta") as db:
        db.add(BankIntegration(enabled=True, api_key="beta-key", corp_id="BETA", user_id="U", aggr_id="A",
                               aggr_name="N", urn="R"))
        db.add(OutlookIntegration(enabled=False))
        db.commit()
    with tenancy.use_tenant(tenancy.get_tenant("beta")):
        beta = tenancy.integration_settings()
    with tenancy.use_tenant(tenancy.get_tenant("alpha")):
        alpha = tenancy.integration_settings()
    assert (beta.ICICI_API_KEY, beta.ICICI_CORP_ID) == ("beta-key", "BETA")
    assert alpha.ICICI_API_KEY == "test-icici_api_key" and alpha.ICICI_CORP_ID == "test-icici_corp_id"
    assert beta.ICICI_CALLBACK_TOKEN == "" and beta.EMAIL_SMTP_AUTH_MODE == "PASSWORD"


def test_add_tenant_records_the_schema_revision_of_an_existing_database(customers, tmp_path, capsys):
    from app.control.cli import main as cli_main

    url = f"sqlite:///{(tmp_path / 'existing.db').as_posix()}"
    _stamp(url, code_head())
    assert cli_main(["add-tenant", "--slug", "existing", "--name", "Existing", "--host", "existing.hrms.test",
                     "--database-url", url]) == 0
    assert read_revision(url) == code_head()
    assert tenancy.get_tenant("existing").schema_revision == code_head()
