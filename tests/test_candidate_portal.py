"""W8 candidate portal: careers host names reach only the public API, links
to candidates use them, and Recruitment keys and files stay per customer."""
import pytest

from app.control import service
from app.control.db import control_session
from app.control.registry import reset_registry
from app.core import tenancy
from app.core.config import settings
from app.core.tenancy import TenancyError
from tests.saas_helpers import API, HOSTS, customers, site  # noqa: F401

JOBS = "beta.jobs.hrms.test"


@pytest.fixture()
def careers(customers):
    with control_session() as session:
        service.add_domain(session, "beta", JOBS, kind=tenancy.DOMAIN_CAREERS)
        session.commit()
    reset_registry()
    return customers


def test_a_careers_host_reaches_only_the_public_api(careers):
    with site(JOBS) as client:
        assert client.get("/health").status_code == 200
        brand = client.get(f"{API}/public/careers/brand")
        assert brand.status_code == 200 and brand.json()["company"] == "Beta Ltd"
        assert client.get(f"{API}/public/careers/logo").status_code == 200
        for path in (f"{API}/site", f"{API}/employees", f"{API}/recruitment/tenants"):
            assert client.get(path).status_code == 404, path
        assert client.post(f"{API}/auth/login", json={"username": "hr.beta", "password": "x"}).status_code == 404
    with site("beta") as client:
        assert client.get(f"{API}/site").status_code == 200


def test_a_careers_host_is_never_the_primary_one(careers):
    tenant = tenancy.get_tenant("beta")
    assert tenant.primary_host == HOSTS["beta"] and tenant.careers_hosts == (JOBS,)
    with control_session() as session:
        with pytest.raises(TenancyError):
            service.add_domain(session, "alpha", "alpha.jobs.hrms.test", primary=True, kind=tenancy.DOMAIN_CAREERS)
        domain = next(d for d in service.get_tenant_row(session, "beta").domains if d.host == JOBS)
        with pytest.raises(TenancyError):
            service.set_primary_domain(session, "beta", domain.id)


def test_candidate_links_use_the_careers_host(careers):
    with tenancy.use_tenant(tenancy.get_tenant("beta")):
        assert tenancy.candidate_base_url() == f"https://{JOBS}"
        assert tenancy.public_base_url() == f"https://{HOSTS['beta']}"
    with tenancy.use_tenant(tenancy.get_tenant("alpha")):
        assert tenancy.candidate_base_url() == f"https://{HOSTS['alpha']}"


def test_lookup_keys_use_each_customers_own_key(careers):
    from app.recruitment.common import keyed
    values = {}
    for slug in ("alpha", "beta"):
        with tenancy.use_tenant(tenancy.get_tenant(slug)):
            values[slug] = keyed("email:someone@example.invalid")
    assert values["alpha"] != values["beta"]


def test_the_original_installation_keeps_its_lookup_keys(careers):
    import hashlib
    import hmac
    from app.recruitment.common import keyed
    value = "email:someone@example.invalid"
    single = hmac.new(settings.FIELD_ENCRYPTION_KEY.encode(), value.encode(), hashlib.sha256).hexdigest()
    with tenancy.use_tenant(tenancy.get_tenant("alpha")):
        assert keyed("email:someone@example.invalid") == single


def test_lookup_keys_survive_a_key_rotation(careers):
    from app.recruitment.common import keyed
    with tenancy.use_tenant(tenancy.get_tenant("beta")):
        before = keyed("email:someone@example.invalid")
    with control_session() as session:
        service.rotate_key(session, "beta")
        session.commit()
    reset_registry()
    with tenancy.use_tenant(tenancy.get_tenant("beta")):
        assert len(tenancy.current_tenant().data_keys) == 2
        assert keyed("email:someone@example.invalid") == before


def test_private_files_get_a_folder_per_customer(careers, tmp_path, monkeypatch):
    from app.recruitment.storage import directory
    monkeypatch.setattr(settings, "RECRUITMENT_PRIVATE_ROOT", str(tmp_path / "private"))
    monkeypatch.setattr(settings, "RECRUITMENT_WEB_INDEX", str(tmp_path / "web" / "index.html"))
    folders = {}
    for slug in ("alpha", "beta"):
        with tenancy.use_tenant(tenancy.get_tenant(slug)):
            folders[slug] = directory(1)
    assert folders["alpha"] != folders["beta"]
    assert folders["beta"] == (tmp_path / "private" / "customers" / "beta" / "recruitment" / "1").resolve()


def test_provisioning_adds_the_careers_host(customers, tmp_path, monkeypatch):
    from app.control import provision as prov
    monkeypatch.setattr(settings, "PROVISIONING_DATABASE_URL", f"sqlite:///{(tmp_path / 'dbs').as_posix()}")
    monkeypatch.setattr(settings, "TENANT_BASE_DOMAIN", "hrms.test")
    monkeypatch.setattr(settings, "TENANT_CAREERS_BASE_DOMAIN", "jobs.hrms.test")
    assert prov.register_customer("acme", "Acme Pvt Ltd")
    reset_registry()
    with control_session() as session:
        domains = {d.host: (d.kind, d.is_primary) for d in service.get_tenant_row(session, "acme").domains}
    assert domains == {"acme.hrms.test": ("app", True), "acme.jobs.hrms.test": ("careers", False)}


def test_application_confirmations_are_limited_per_address(careers):
    from app.recruitment.files import allowed
    with tenancy.tenant_session("beta") as db:
        answers = [allowed(db, "apply-mail:same", 3, 3600) for _ in range(5)]
        db.commit()
    assert answers == [True, True, True, False, False]


def test_job_pages_on_a_careers_host_use_the_candidate_build(careers, tmp_path, monkeypatch):
    from app.recruitment.sites import web_index
    monkeypatch.setattr(settings, "RECRUITMENT_WEB_INDEX", "hr/index.html")
    monkeypatch.setattr(settings, "RECRUITMENT_CANDIDATE_WEB_INDEX", "candidate/index.html")
    with tenancy.use_tenant(tenancy.get_tenant("beta")):
        assert web_index(JOBS) == "candidate/index.html"
        assert web_index(HOSTS["beta"]) == "hr/index.html"
