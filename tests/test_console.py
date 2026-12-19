"""SaaS phase 3: the provider console API (staff sign-in with two-factor,
customers, modules, host names, support access, releases, health)."""
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text

from app.control import migrate_all as release
from app.control import provision as prov
from app.control import support
from app.control.cli import main as cli_main
from app.control.console import background
from app.control.console import customers as console_customers
from app.control.console.security import current_step, totp_code
from app.control.db import control_session
from app.control.models import ControlJobRun, ProviderAudit, ProviderUser
from app.control.schema import code_head
from app.control.sealing import unseal
from app.core import tenancy
from app.core.config import settings
from app.core.security import hash_password
from app.main import app
from app.models import Base
from app.models.audit import AuditLog
from app.models.email import EmailMessage
from tests.saas_helpers import API, HOSTS, bearer, customers, login, site  # noqa: F401

CONSOLE = "admin.hrms.test"
CAPI = "/control-api"
STAFF = {"owner": ("Owner", "OwnerPass-2026"), "helper": ("Support", "HelperPass-2026"),
         "money": ("Billing", "MoneyPass-2026")}


@pytest.fixture()
def console(customers, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CONSOLE_HOSTS", CONSOLE)
    monkeypatch.setattr(settings, "TENANT_BASE_DOMAIN", "hrms.test")
    monkeypatch.setattr(settings, "PROVISIONING_DATABASE_URL", f"sqlite:///{(tmp_path / 'dbs').as_posix()}")
    monkeypatch.setattr(settings, "SERVER_PUBLIC_IPS", "20.0.0.1")
    monkeypatch.setattr(background, "INLINE", True)
    monkeypatch.setattr(support, "_checked", {})
    with control_session() as session:
        for username, (role, password) in STAFF.items():
            session.add(ProviderUser(username=username, display_name=username.title(), role=role,
                                     hashed_password=hash_password(password), must_change_password=False))
        session.commit()
    return TestClient(app, base_url=f"http://{CONSOLE}")


def _code(username: str) -> str:
    with control_session() as session:
        user = session.scalar(select(ProviderUser).where(ProviderUser.username == username))
        step = max(current_step(), (user.totp_last_step or 0) + 1)
        return totp_code(unseal(user.totp_secret_sealed), step)


def sign_in(client: TestClient, username: str) -> dict:
    first = client.post(f"{CAPI}/auth/login", json={"username": username, "password": STAFF[username][1]})
    assert first.status_code == 200, first.text
    step = first.json()
    path = "enroll" if step["stage"] == "enroll" else "verify"
    done = client.post(f"{CAPI}/auth/{path}", json={"challenge": step["challenge"], "code": _code(username)})
    assert done.status_code == 200, done.text
    return bearer(done.json()["access_token"])


def _fake_migrate(slug: str) -> None:
    url = tenancy.get_tenant(slug).database_url
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
        conn.execute(text("DELETE FROM alembic_version"))
        conn.execute(text("INSERT INTO alembic_version VALUES (:r)"), {"r": code_head()})
    engine.dispose()


# --- where the console lives -------------------------------------------------

def test_console_api_answers_only_on_the_console_host(console, monkeypatch):
    with site("alpha") as client:
        assert client.post(f"{CAPI}/auth/login", json={"username": "owner", "password": "x"}).status_code == 404
    assert console.post(f"{CAPI}/auth/login", json={"username": "owner", "password": "x"}).status_code == 401
    monkeypatch.setattr(settings, "TENANCY_MODE", "single")
    assert console.post(f"{CAPI}/auth/login", json={"username": "owner", "password": "x"}).status_code == 404


# --- sign-in ---------------------------------------------------------------------

def test_sign_in_needs_the_password_and_an_authenticator_code(console):
    first = console.post(f"{CAPI}/auth/login", json={"username": "owner", "password": STAFF["owner"][1]}).json()
    assert first["stage"] == "enroll" and first["otpauth_uri"].startswith("otpauth://totp/")
    wrong = console.post(f"{CAPI}/auth/enroll", json={"challenge": first["challenge"], "code": "000000"})
    assert wrong.status_code == 401
    code = _code("owner")
    done = console.post(f"{CAPI}/auth/enroll", json={"challenge": first["challenge"], "code": code})
    assert done.status_code == 200
    headers = bearer(done.json()["access_token"])
    assert console.get(f"{CAPI}/auth/me", headers=headers).json()["totp_enabled"] is True

    second = console.post(f"{CAPI}/auth/login", json={"username": "owner", "password": STAFF["owner"][1]}).json()
    assert second["stage"] == "verify" and "secret" not in {k for k, v in second.items() if v}
    replay = console.post(f"{CAPI}/auth/verify", json={"challenge": second["challenge"], "code": code})
    assert replay.status_code == 401
    assert console.post(f"{CAPI}/auth/verify", json={"challenge": first["challenge"], "code": _code("owner")}
                        ).status_code == 401


def test_new_logins_must_change_their_password_first(console):
    with control_session() as session:
        session.scalar(select(ProviderUser).where(ProviderUser.username == "helper")).must_change_password = True
        session.commit()
    headers = sign_in(console, "helper")
    assert console.get(f"{CAPI}/customers", headers=headers).status_code == 403
    weak = console.post(f"{CAPI}/auth/change-password", headers=headers,
                        json={"current_password": STAFF["helper"][1], "new_password": "short1"})
    assert weak.status_code == 400
    changed = console.post(f"{CAPI}/auth/change-password", headers=headers,
                           json={"current_password": STAFF["helper"][1], "new_password": "Brand-new-pass-77"})
    assert changed.status_code == 200
    assert console.get(f"{CAPI}/auth/me", headers=headers).status_code == 401
    fresh = bearer(changed.json()["access_token"])
    assert console.get(f"{CAPI}/customers", headers=fresh).status_code == 200


def test_wrong_passwords_lock_the_login(console):
    for _ in range(4):
        assert console.post(f"{CAPI}/auth/login", json={"username": "money", "password": "nope"}).status_code == 401
    assert console.post(f"{CAPI}/auth/login", json={"username": "money", "password": "nope"}).status_code == 423
    assert console.post(f"{CAPI}/auth/login",
                        json={"username": "money", "password": STAFF["money"][1]}).status_code == 423


def test_console_and_customer_tokens_never_cross(console):
    headers = sign_in(console, "owner")
    with site("alpha") as client:
        assert client.get(f"{API}/auth/me", headers=headers).status_code == 401
        customer = bearer(login(client, "alpha").json()["access_token"])
    assert console.get(f"{CAPI}/auth/me", headers=customer).status_code == 401


# --- customers ---------------------------------------------------------------------

def test_roles_limit_what_staff_can_do(console):
    helper, money = sign_in(console, "helper"), sign_in(console, "money")
    assert console.post(f"{CAPI}/customers", headers=helper, json={"slug": "acme", "name": "Acme"}).status_code == 403
    assert console.put(f"{CAPI}/customers/beta", headers=helper, json={"plan": "trial"}).status_code == 403
    assert console.put(f"{CAPI}/customers/beta", headers=money, json={"plan": "trial"}).json()["plan"] == "trial"
    assert console.post(f"{CAPI}/customers/beta/suspend", headers=money).status_code == 403
    assert console.get(f"{CAPI}/users", headers=money).status_code == 403


def test_a_customer_created_in_the_console_is_ready_to_sign_in(console, monkeypatch):
    monkeypatch.setattr(prov, "migrate_customer", _fake_migrate)
    owner = sign_in(console, "owner")
    created = console.post(f"{CAPI}/customers", headers=owner,
                           json={"slug": "acme", "name": "Acme Pvt Ltd", "modules": ["payroll", "leave"]})
    assert created.status_code == 202, created.text
    customer = console.get(f"{CAPI}/customers/acme", headers=owner).json()
    assert customer["status"] == "Active" and customer["first_login_ready"] is True
    assert customer["primary_host"] == "acme.hrms.test" and customer["modules"] == ["payroll", "leave"]

    shown = console.post(f"{CAPI}/customers/acme/first-login", headers=owner).json()
    assert shown["username"] == "hr.admin" and shown["sign_in_url"] == "https://acme.hrms.test/"
    assert console.post(f"{CAPI}/customers/acme/first-login", headers=owner).status_code == 404
    with site("acme.hrms.test") as client:
        signed_in = client.post(f"{API}/auth/login",
                                json={"username": "hr.admin", "password": shown["temporary_password"]})
        assert signed_in.status_code == 200
        assert client.get(f"{API}/site").json()["modules"] == ["payroll", "leave"]
    duplicate = console.post(f"{CAPI}/customers", headers=owner, json={"slug": "acme", "name": "Acme again"})
    assert duplicate.status_code == 400
    with control_session() as session:
        actions = {a.action for a in session.scalars(select(ProviderAudit).where(ProviderAudit.tenant_slug == "acme"))}
    assert {"customer.create", "customer.first_login_shown"} <= actions


def test_a_module_switched_off_hides_its_api(console):
    owner = sign_in(console, "owner")
    updated = console.put(f"{CAPI}/customers/beta", headers=owner, json={"modules": {"payroll": False}})
    assert "payroll" not in updated.json()["modules"]
    with site("beta") as client:
        headers = bearer(login(client, "beta").json()["access_token"])
        refused = client.get(f"{API}/payroll-runs", headers=headers)
        assert refused.status_code == 403 and "Payroll" in refused.json()["detail"]
        assert client.get(f"{API}/leave-types", headers=headers).status_code == 200
        assert "payroll" not in client.get(f"{API}/site").json()["modules"]
    with site("alpha") as client:
        headers = bearer(login(client, "alpha").json()["access_token"])
        assert client.get(f"{API}/payroll-runs", headers=headers).status_code == 200


def test_a_customers_own_domain_is_routed_only_after_its_dns_is_checked(console, monkeypatch):
    owner = sign_in(console, "owner")
    added = console.post(f"{CAPI}/customers/beta/domains", headers=owner, json={"host": "hr.beta-corp.com"})
    domain = next(d for d in added.json()["domains"] if d["host"] == "hr.beta-corp.com")
    assert domain["verified"] is False and domain["dns_record"] == "CNAME  hr.beta-corp.com  ->  beta.hrms.test"
    with site("hr.beta-corp.com") as client:
        assert client.post(f"{API}/auth/login", json={"username": "x", "password": "y"}).status_code == 404

    monkeypatch.setattr(console_customers, "resolve", lambda host: {"10.9.9.9"})
    wrong = console.post(f"{CAPI}/customers/beta/domains/{domain['id']}/verify", headers=owner)
    assert wrong.status_code == 400 and "not to this server" in wrong.json()["detail"]
    monkeypatch.setattr(console_customers, "resolve", lambda host: {"20.0.0.1"})
    assert console.post(f"{CAPI}/customers/beta/domains/{domain['id']}/verify", headers=owner).status_code == 200
    with site("hr.beta-corp.com") as client:
        assert login(client, "beta").status_code == 200
    primary = next(d for d in added.json()["domains"] if d["is_primary"])
    assert console.delete(f"{CAPI}/customers/beta/domains/{primary['id']}", headers=owner).status_code == 400


def test_suspend_resume_and_deletion(console):
    owner = sign_in(console, "owner")
    assert console.post(f"{CAPI}/customers/beta/suspend", headers=owner).json()["status"] == "Suspended"
    with site("beta") as client:
        assert login(client, "beta").status_code == 403
    assert console.post(f"{CAPI}/customers/beta/resume", headers=owner).json()["status"] == "Active"
    with site("beta") as client:
        assert login(client, "beta").status_code == 200

    assert console.post(f"{CAPI}/customers/beta/request-deletion", headers=owner,
                        json={"confirm": "bet"}).status_code == 400
    deleting = console.post(f"{CAPI}/customers/beta/request-deletion", headers=owner, json={"confirm": "beta"})
    assert deleting.json()["status"] == "Deleting" and deleting.json()["deletion_due"]
    early = console.post(f"{CAPI}/customers/beta/delete", headers=owner, json={"confirm": "beta"})
    assert early.status_code == 400 and "can be deleted from" in early.json()["detail"]
    assert console.post(f"{CAPI}/customers/alpha/request-deletion", headers=owner,
                        json={"confirm": "alpha"}).status_code == 400
    assert console.post(f"{CAPI}/customers/beta/resume", headers=owner).json()["status"] == "Active"


# --- support access --------------------------------------------------------------

def test_support_access_is_read_only_time_boxed_and_visible_to_the_customer(console):
    helper = sign_in(console, "helper")
    assert console.post(f"{CAPI}/support-access", headers=helper,
                        json={"tenant_slug": "beta", "reason": "short"}).status_code == 400
    assert console.post(f"{CAPI}/support-access", headers=helper,
                        json={"tenant_slug": "beta", "reason": "Payroll run question", "hours": 5}).status_code == 400
    assert console.post(f"{CAPI}/support-access", headers=helper,
                        json={"tenant_slug": "beta", "reason": "Payroll run question",
                              "allow_changes": True}).status_code == 403
    grant = console.post(f"{CAPI}/support-access", headers=helper,
                         json={"tenant_slug": "beta", "reason": "Ticket 42: payroll run question", "hours": 2}).json()
    opened = console.post(f"{CAPI}/support-access/{grant['id']}/open", headers=helper).json()
    assert opened["url"].startswith("https://beta.hrms.test/support-login#token=")
    token = bearer(opened["url"].split("#token=", 1)[1])

    with site("beta") as client:
        me = client.get(f"{API}/auth/me", headers=token).json()
        assert me["username"] == "staunch.support" and me["support"]["read_only"] is True
        assert client.get(f"{API}/employees", headers=token).status_code == 200
        refused = client.post(f"{API}/departments", headers=token, json={"name": "Support made this"})
        assert refused.status_code == 403 and "read-only" in refused.json()["detail"]
        assert client.post(f"{API}/auth/login", json={"username": "staunch.support", "password": "x"}
                           ).status_code == 401
    with site("alpha") as client:
        assert client.get(f"{API}/auth/me", headers=token).status_code == 401
    with tenancy.tenant_session("beta") as db:
        visit = db.scalar(select(AuditLog).where(AuditLog.action == "support.visit"))
        assert "Helper" in visit.summary and "Ticket 42" in visit.summary

    owner = sign_in(console, "owner")
    assert console.post(f"{CAPI}/support-access/{grant['id']}/open", headers=owner).status_code == 403
    assert console.post(f"{CAPI}/support-access/{grant['id']}/revoke", headers=owner).json()["active"] is False
    with site("beta") as client:
        assert client.get(f"{API}/auth/me", headers=token).status_code == 401


def test_an_owner_can_allow_changes_during_support(console):
    owner = sign_in(console, "owner")
    grant = console.post(f"{CAPI}/support-access", headers=owner,
                         json={"tenant_slug": "beta", "reason": "Fix the department names", "hours": 1,
                               "allow_changes": True}).json()
    url = console.post(f"{CAPI}/support-access/{grant['id']}/open", headers=owner).json()["url"]
    with site("beta") as client:
        made = client.post(f"{API}/departments", headers=bearer(url.split("#token=", 1)[1]),
                           json={"name": "Support made this", "code": "SUP"})
        assert made.status_code in (200, 201), made.text


# --- releases and health --------------------------------------------------------

def test_a_release_from_the_console_migrates_every_customer(console, monkeypatch):
    order = []

    def fake_alembic(slug, *args):
        order.append(slug)
        _fake_migrate(slug)
        return True, "ok"

    monkeypatch.setattr(release, "run_alembic", fake_alembic)
    owner = sign_in(console, "owner")
    started = console.post(f"{CAPI}/releases", headers=owner, json={"backup": False})
    assert started.status_code == 202
    run = console.get(f"{CAPI}/releases/{started.json()['id']}", headers=owner).json()
    assert run["status"] == "Succeeded" and sorted(r["slug"] for r in run["results"]) == ["alpha", "beta", "gamma"]
    assert order[0] == "alpha"
    status = console.get(f"{CAPI}/releases/status", headers=owner).json()
    assert not any(c["behind"] for c in status["customers"])
    assert console.post(f"{CAPI}/releases", headers=sign_in(console, "helper"), json={}).status_code == 403


def test_health_flags_failed_jobs_and_emails(console):
    with control_session() as session:
        session.add(ControlJobRun(tenant_slug="beta", job="attendance_daily_sync", status="Failed",
                                  error="Matrix timed out", finished_at=datetime.now(timezone.utc)))
        session.commit()
    with tenancy.tenant_session("beta") as db:
        db.add(EmailMessage(to_address="a@b.c", subject="s", html="h", status="FAILED"))
        db.commit()
    rows = {h["slug"]: h for h in console.get(f"{CAPI}/health", headers=sign_in(console, "helper")).json()}
    assert rows["beta"]["error"] is None, rows["beta"]["error"]
    assert rows["beta"]["failed_jobs_24h"] == 1 and rows["beta"]["failed_emails"] == 1
    assert "Matrix timed out" in rows["beta"]["last_job_error"]
    assert not rows["alpha"]["problems"] and rows["alpha"]["database_bytes"] > 0


# --- staff logins ---------------------------------------------------------------

def test_owners_manage_staff_logins_but_keep_one_owner(console):
    owner = sign_in(console, "owner")
    created = console.post(f"{CAPI}/users", headers=owner,
                           json={"username": "Priya", "display_name": "Priya S", "role": "Support"}).json()
    assert created["user"]["username"] == "priya" and created["user"]["must_change_password"] is True
    assert len(created["temporary_password"]) == 14
    me = console.get(f"{CAPI}/auth/me", headers=owner).json()
    assert console.put(f"{CAPI}/users/{me['id']}", headers=owner, json={"role": "Support"}).status_code == 400
    reset = console.post(f"{CAPI}/users/{created['user']['id']}/reset-2fa", headers=owner).json()
    assert reset["totp_enabled"] is False


def test_cli_creates_a_console_login(console, capsys):
    assert cli_main(["create-console-user", "--username", "ravi", "--name", "Ravi K", "--role", "Owner"]) == 0
    assert "Temporary password (shown once)" in capsys.readouterr().out
    assert cli_main(["create-console-user", "--username", "ravi", "--name", "Ravi K"]) == 1


def test_a_long_setup_error_keeps_its_cause():
    from app.control.provision import _clip

    text = "Step 'migrate' failed: TenancyError: boom\n" + "  File x.py, line 1\n" * 500 + "OperationalError: the real cause"
    clipped = _clip(text)
    assert len(clipped) <= 4000
    assert clipped.startswith("Step 'migrate' failed")
    assert clipped.endswith("OperationalError: the real cause")
    assert _clip("short") == "short"
