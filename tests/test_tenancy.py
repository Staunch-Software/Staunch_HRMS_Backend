"""SaaS tenancy: one database per customer, chosen by host name.

Three customers on three SQLite files plus a control database: alpha (owns
the .env integrations), beta (two host names) and gamma (suspended).
"""
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from jose import jwt
from sqlalchemy import select, text

from app.control import service
from app.control.cli import main as cli_main
from app.control.db import control_engine, control_session
from app.control.models import ControlTenant
from app.control.registry import normalize_host, reset_registry
from app.core import db as core_db
from app.core import tenancy
from app.core.config import settings
from app.core.crypto import EncryptionKeyError, decrypt_str, encrypt_str, hmac_hash
from app.core.security import create_access_token
from app.models.org import Department
from app.models.user import AdminUser
from app.services.email.template import app_url
from app.services.icici_api.client import REQUIRED_CORE_SETTINGS
from tests.saas_helpers import API, HOSTS, bearer, customers, login, site  # noqa: F401


def test_unknown_host_is_refused_but_health_answers(customers):
    with site("nobody.hrms.test") as client:
        response = client.get(f"{API}/departments")
        assert response.status_code == 404
        assert response.json()["detail"] == "Unknown site."
        assert response.headers["x-content-type-options"] == "nosniff"
        assert client.get("/health").json() == {"status": "ok"}


def test_suspended_and_unfinished_customers_are_refused(customers):
    with site("gamma") as client:
        assert client.post(f"{API}/auth/login", json={"username": "x", "password": "y"}).status_code == 403
    with control_session() as session:
        service.set_status(session, "beta", tenancy.STATUS_PROVISIONING)
        session.commit()
    with site("beta") as client:
        assert login(client, "beta").status_code == 503


def test_each_host_signs_in_against_its_own_database(customers):
    with site("alpha") as client:
        assert login(client, "alpha").status_code == 200
        assert login(client, "beta").status_code == 401
    with site("careers.beta.example") as client:
        token = login(client, "beta").json()["access_token"]
        assert client.get(f"{API}/auth/me", headers=bearer(token)).json()["username"] == "hr.beta"


def test_a_token_only_works_for_the_customer_that_issued_it(customers):
    with site("alpha") as alpha:
        alpha_token = login(alpha, "alpha").json()["access_token"]
        assert alpha.get(f"{API}/auth/me", headers=bearer(alpha_token)).status_code == 200
    assert jwt.get_unverified_claims(alpha_token)["tid"] == "alpha"

    expires = datetime.now(timezone.utc) + timedelta(minutes=5)
    alpha_key = tenancy.jwt_signing_key(tenancy.get_tenant("alpha"))
    forged = jwt.encode({"sub": "hr.beta", "tid": "beta", "tv": 0, "exp": expires}, alpha_key, algorithm="HS256")
    root_signed = jwt.encode({"sub": "hr.beta", "tv": 0, "exp": expires}, settings.JWT_SECRET_KEY,
                             algorithm="HS256")
    with site("beta") as beta:
        for token in (alpha_token, forged, root_signed):
            assert beta.get(f"{API}/auth/me", headers=bearer(token)).status_code == 401


def test_records_created_on_one_customer_never_reach_another(customers):
    with site("alpha") as alpha:
        token = login(alpha, "alpha").json()["access_token"]
        created = alpha.post(f"{API}/departments", json={"name": "Alpha Ops", "code": "OPS"}, headers=bearer(token))
        assert created.status_code == 201, created.text
    with site("beta") as beta:
        token = login(beta, "beta").json()["access_token"]
        assert beta.get(f"{API}/departments", headers=bearer(token)).json() == []
        again = beta.post(f"{API}/departments", json={"name": "Beta Ops", "code": "OPS"}, headers=bearer(token))
        assert again.status_code == 201, again.text
    for slug, name in (("alpha", "Alpha Ops"), ("beta", "Beta Ops")):
        with tenancy.tenant_session(slug) as db:
            assert [d.name for d in db.scalars(select(Department))] == [name]


def test_encrypted_values_need_their_own_customers_key(customers):
    with tenancy.use_tenant(tenancy.get_tenant("alpha")):
        sealed = encrypt_str("ABCDE1234F")
        alpha_hash = hmac_hash("ABCDE1234F")
        assert decrypt_str(sealed) == "ABCDE1234F"
    with tenancy.use_tenant(tenancy.get_tenant("beta")):
        with pytest.raises(EncryptionKeyError):
            decrypt_str(sealed)
        assert hmac_hash("ABCDE1234F") != alpha_hash


def test_without_a_customer_nothing_opens(customers):
    assert tenancy.current_tenant() is None
    with pytest.raises(tenancy.NoTenantError):
        core_db.SessionLocal()
    with pytest.raises(EncryptionKeyError):
        encrypt_str("secret")
    with pytest.raises(tenancy.NoTenantError):
        create_access_token("someone")
    with pytest.raises(tenancy.UnknownTenantError):
        tenancy.get_tenant("nobody")


def test_customer_secrets_are_sealed_in_the_control_database(customers, monkeypatch):
    with control_engine().connect() as connection:
        sealed_urls = [row[0] for row in connection.execute(text("SELECT database_url_sealed FROM tenants"))]
        sealed_keys = [row[0] for row in connection.execute(text("SELECT key_sealed FROM tenant_keys"))]
    assert sealed_urls and all("sqlite" not in value for value in sealed_urls)
    assert len(sealed_keys) == 3
    assert tenancy.get_tenant("alpha").database_url == customers["alpha"]

    monkeypatch.setattr(settings, "TENANCY_MASTER_KEY", Fernet.generate_key().decode())
    reset_registry()
    with pytest.raises(tenancy.TenancyError):
        tenancy.get_tenant("alpha")


def test_jobs_run_once_per_active_customer_and_failures_stay_contained(customers):
    seen = []

    def job():
        slug = tenancy.current_tenant().slug
        seen.append(slug)
        with core_db.SessionLocal() as db:
            assert db.scalar(select(AdminUser.username)) == f"hr.{slug}"
        if slug == "alpha":
            raise RuntimeError("alpha broke")
        return "done"

    results = tenancy.for_each_tenant(job)
    assert seen == ["alpha", "beta"]
    assert isinstance(results["alpha"], RuntimeError) and results["beta"] == "done"
    assert list(tenancy.for_each_tenant(lambda: None, env_integrations_only=True)) == ["alpha"]


def test_env_integrations_belong_to_one_customer_only(customers):
    with site("alpha") as alpha:
        token = login(alpha, "alpha").json()["access_token"]
        assert alpha.get(f"{API}/icici/config-status", headers=bearer(token)).json()["configured"] is True
        assert alpha.get(f"{API}/icici/callback/alpha-callback-token").json() == {"status": "ok"}
    with site("beta") as beta:
        token = login(beta, "beta").json()["access_token"]
        status = beta.get(f"{API}/icici/config-status", headers=bearer(token)).json()
        assert status["configured"] is False and set(status["missing_fields"]) == set(REQUIRED_CORE_SETTINGS)
        assert beta.get(f"{API}/icici/callback/alpha-callback-token").status_code == 404


def test_email_links_point_at_the_customers_own_site(customers):
    with tenancy.use_tenant(tenancy.get_tenant("beta")):
        assert app_url("/portal/payslips") == "https://beta.hrms.test/portal/payslips"


def test_key_rotation_keeps_older_values_readable(customers):
    with tenancy.use_tenant(tenancy.get_tenant("beta")):
        old_value = encrypt_str("old secret")
    with control_session() as session:
        service.rotate_key(session, "beta")
        session.commit()
    rotated = tenancy.get_tenant("beta")
    assert len(rotated.data_keys) == 2
    with tenancy.use_tenant(rotated):
        assert decrypt_str(old_value) == "old secret"
        assert decrypt_str(encrypt_str("new secret")) == "new secret"


@pytest.mark.parametrize("slug,host,message", [
    ("A", "a.hrms.test", "Customer code"),
    ("admin", "a.hrms.test", "reserved"),
    ("beta", "new.hrms.test", "already exists"),
    ("delta", "beta.hrms.test", "already belongs"),
    ("delta", "not a host", "not a valid host"),
])
def test_bad_customer_details_are_refused(customers, slug, host, message):
    with control_session() as session:
        with pytest.raises(tenancy.TenancyError, match=message):
            service.add_tenant(session, slug=slug, name="X", database_url="sqlite://", hosts=[host])


def test_only_one_customer_can_own_the_env_integrations(customers):
    with control_session() as session:
        with pytest.raises(tenancy.TenancyError, match="alpha"):
            service.add_tenant(session, slug="delta", name="Delta", database_url="sqlite://",
                               hosts=["delta.hrms.test"], env_integrations=True)


def test_host_names_are_matched_without_port_case_or_trailing_dot(customers):
    assert normalize_host("Alpha.HRMS.test:8443") == "alpha.hrms.test"
    assert normalize_host("alpha.hrms.test.") == "alpha.hrms.test"
    assert normalize_host("[::1]:8010") == "::1"
    with site("ALPHA.hrms.test:443") as client:
        assert login(client, "alpha").status_code == 200


def test_cli_adds_and_lists_customers_without_printing_secrets(customers, capsys):
    assert cli_main(["add-tenant", "--slug", "delta", "--name", "Delta Ltd", "--host", "delta.hrms.test",
                     "--database-url", "sqlite:///delta-secret-path.db"]) == 0
    assert cli_main(["set-status", "--slug", "delta", "--status", "Suspended"]) == 0
    assert cli_main(["list"]) == 0
    output = capsys.readouterr().out
    assert "delta" in output and "Suspended" in output and "delta-secret-path" not in output
    assert cli_main(["add-tenant", "--slug", "delta", "--name", "Again", "--database-url", "sqlite://"]) == 1
    with control_session() as session:
        assert session.scalar(select(ControlTenant.status).where(ControlTenant.slug == "delta")) == "Suspended"


def test_single_mode_behaves_as_before():
    assert not tenancy.is_multi_tenant()
    assert tenancy.current_tenant().slug == tenancy.DEFAULT_SLUG
    assert "tid" not in jwt.get_unverified_claims(create_access_token("someone"))
    with core_db.SessionLocal() as db:
        assert db.get_bind() is core_db.engine
    assert tenancy.integration_settings() is settings
    assert tenancy.public_base_url() == settings.APP_BASE_URL
