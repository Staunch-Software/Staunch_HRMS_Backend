"""Recruitment in multi-customer mode: module switch, per-customer jobs, CLI."""
import sys

import pytest

from app.control import service
from app.control.db import control_session
from app.control.registry import reset_registry
from app.core import tenancy
from app.recruitment import scheduler
from tests.saas_helpers import API, bearer, customers, login, site  # noqa: F401


def switch_off(slug):
    with control_session() as session:
        service.set_modules(session, slug, {"recruitment": False})
        session.commit()
    reset_registry()


def test_recruitment_follows_the_module_switch(customers):
    switch_off("beta")
    with site("alpha") as alpha:
        token = login(alpha, "alpha").json()["access_token"]
        assert alpha.get(f"{API}/recruitment/tenants", headers=bearer(token)).status_code == 200
    with site("beta") as beta:
        token = login(beta, "beta").json()["access_token"]
        refused = beta.get(f"{API}/recruitment/tenants", headers=bearer(token))
        assert refused.status_code == 403 and "Recruitment" in refused.json()["detail"]
        assert beta.get(f"{API}/public/careers/domain").status_code == 403
        assert "recruitment" not in beta.get(f"{API}/site").json()["modules"]


def test_jobs_run_per_customer_with_recruitment_on(customers, monkeypatch):
    switch_off("beta")
    seen = []
    monkeypatch.setattr(scheduler, "run", lambda **kw: seen.append((tenancy.current_tenant().slug, kw)))
    scheduler.tick_all_customers(daily=False)
    scheduler.tick_all_customers(daily=True)
    assert seen == [("alpha", {"maintenance": False, "deliveries": True}),
                    ("alpha", {"maintenance": True, "deliveries": False})]


def test_failed_job_is_recorded_as_failed(customers, monkeypatch):
    from app.control.models import ControlJobRun

    def broken(**_kw):
        raise RuntimeError("queue broke")
    monkeypatch.setattr(scheduler, "run", broken)
    scheduler.tick_all_customers(daily=False)
    with control_session() as session:
        runs = {r.tenant_slug: r.status for r in session.query(ControlJobRun).filter_by(job="recruitment_delivery")}
    assert runs == {"alpha": "Failed", "beta": "Failed"}


@pytest.mark.parametrize("module", ["app.recruitment.configure", "app.recruitment.readiness", "app.recruitment.sites"])
def test_cli_needs_a_customer_in_multi_mode(customers, monkeypatch, module, capsys):
    import importlib
    main = importlib.import_module(module).main
    args = {"app.recruitment.sites": ["x", "alpha-careers", "verify"]}.get(module, ["x", "alpha-careers"])
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as stop:
        main()
    assert stop.value.code == 2 and "--customer is required" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", args + ["--customer", "nosuch"])
    with pytest.raises(SystemExit):
        main()
    assert "does not exist" in capsys.readouterr().err
