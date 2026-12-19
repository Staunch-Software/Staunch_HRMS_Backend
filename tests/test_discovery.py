"""SaaS W9: the mobile app's company-code lookup and the public logo."""
import pytest
from fastapi.testclient import TestClient

from app.control import discovery
from app.control.db import control_session
from app.control import service
from app.core import tenancy
from app.core.config import settings
from app.main import app
from tests.saas_helpers import API, HOSTS, customers, site  # noqa: F401

LOOKUP = "app.hrms.test"


@pytest.fixture()
def lookup(customers, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "DISCOVERY_HOSTS", LOOKUP)
    monkeypatch.setattr(settings, "DISCOVERY_FAILURE_LIMIT", 3)
    discovery.reset()
    yield TestClient(app, base_url=f"http://{LOOKUP}")
    discovery.reset()


def test_a_company_code_returns_only_name_logo_and_api_address(lookup):
    response = lookup.get("/api/discover/Beta ")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "code": "beta",
        "name": "Beta Ltd",
        "api_base_url": f"https://{HOSTS['beta']}/api/v1",
        "logo_url": f"https://{HOSTS['beta']}/api/v1/site/logo",
    }


def test_the_api_address_follows_the_configured_template(lookup, monkeypatch):
    monkeypatch.setattr(settings, "DISCOVERY_API_URL", "http://{host}:8030/api/v1/")
    assert lookup.get("/api/discover/alpha").json()["api_base_url"] == f"http://{HOSTS['alpha']}:8030/api/v1"


def test_a_suspended_company_is_found_so_its_staff_see_why_they_cannot_sign_in(lookup):
    assert lookup.get("/api/discover/gamma").status_code == 200


def test_unknown_and_unfinished_companies_look_the_same(lookup):
    with control_session() as session:
        service.set_status(session, "beta", tenancy.STATUS_PROVISIONING)
        session.commit()
    for code in ("nosuch", "beta", "x", "al_pha"):
        response = lookup.get(f"/api/discover/{code}")
        assert response.status_code == 404
        assert response.json()["detail"] == discovery.NOT_FOUND
        discovery.reset()


def test_guessing_codes_is_refused_after_the_limit(lookup):
    for code in ("one1", "two2", "three3"):
        assert lookup.get(f"/api/discover/{code}").status_code == 404
    blocked = lookup.get("/api/discover/alpha")
    assert blocked.status_code == 429
    assert "10 minutes" in blocked.json()["detail"]


def test_successful_lookups_do_not_count_towards_the_limit(lookup):
    for _ in range(5):
        assert lookup.get("/api/discover/alpha").status_code == 200


def test_the_lookup_exists_only_on_its_own_host_and_in_multi_mode(lookup, monkeypatch):
    assert site("alpha").get("/api/discover/alpha").status_code == 404
    monkeypatch.setattr(settings, "DISCOVERY_HOSTS", "")
    assert lookup.get("/api/discover/alpha").status_code == 404
    monkeypatch.setattr(settings, "DISCOVERY_HOSTS", LOOKUP)
    monkeypatch.setattr(settings, "TENANCY_MODE", "single")
    assert lookup.get("/api/discover/alpha").status_code == 404


def test_the_company_logo_is_public_on_the_company_site(customers):  # noqa: F811
    response = site("alpha").get(f"{API}/site/logo")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/")
    assert response.content[:4] == b"\x89PNG"
