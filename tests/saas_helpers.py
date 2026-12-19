"""Shared setup for the SaaS tests: three customers on three SQLite files
plus a control database. alpha owns the .env integrations, beta has two host
names, gamma is suspended."""
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app.control import service
from app.control.db import control_engine, control_session, reset_control_engine
from app.control.models import ControlBase
from app.control.registry import reset_registry
from app.core import db as core_db
from app.core import tenancy
from app.core.config import settings
from app.core.security import hash_password
from app.main import app
from app.models import Base
from app.models.user import AdminUser
from app.services.icici_api.client import REQUIRED_CORE_SETTINGS

API = "/api/v1"
PASSWORDS = {"alpha": "AlphaPass1", "beta": "BetaPass12"}
HOSTS = {"alpha": "alpha.hrms.test", "beta": "beta.hrms.test", "gamma": "gamma.hrms.test"}


@pytest.fixture()
def customers(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TENANCY_MODE", "multi")
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{(tmp_path / 'control.db').as_posix()}")
    monkeypatch.setattr(settings, "TENANCY_MASTER_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "TENANT_CACHE_SECONDS", 0)
    monkeypatch.setattr(settings, "ICICI_CALLBACK_TOKEN", "alpha-callback-token")
    monkeypatch.setattr(settings, "ICICI_CALLBACK_ALLOWED_IPS", "")
    for name in REQUIRED_CORE_SETTINGS:
        monkeypatch.setattr(settings, name, f"test-{name.lower()}")
    reset_control_engine()
    reset_registry()
    core_db.dispose_tenant_engines()
    ControlBase.metadata.create_all(control_engine())

    urls = {}
    for slug in HOSTS:
        url = f"sqlite:///{(tmp_path / f'{slug}.db').as_posix()}"
        engine = create_engine(url)
        Base.metadata.create_all(engine)
        engine.dispose()
        urls[slug] = url
    with control_session() as session:
        service.add_tenant(session, slug="alpha", name="Alpha Ltd", database_url=urls["alpha"],
                           hosts=[HOSTS["alpha"]], env_integrations=True)
        service.add_tenant(session, slug="beta", name="Beta Ltd", database_url=urls["beta"],
                           hosts=[HOSTS["beta"], "careers.beta.example"])
        service.add_tenant(session, slug="gamma", name="Gamma Ltd", database_url=urls["gamma"],
                           hosts=[HOSTS["gamma"]], status=tenancy.STATUS_SUSPENDED)
        session.commit()
    for slug, password in PASSWORDS.items():
        with tenancy.tenant_session(slug) as db:
            db.add(AdminUser(username=f"hr.{slug}", hashed_password=hash_password(password), is_active=True))
            db.commit()
    app.dependency_overrides.clear()
    yield urls
    reset_registry()
    core_db.dispose_tenant_engines()
    reset_control_engine()


def site(slug_or_host: str) -> TestClient:
    return TestClient(app, base_url=f"http://{HOSTS.get(slug_or_host, slug_or_host)}")


def login(client: TestClient, slug: str):
    return client.post(f"{API}/auth/login", json={"username": f"hr.{slug}", "password": PASSWORDS[slug]})


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}
