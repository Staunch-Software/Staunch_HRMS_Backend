"""Module switches for resignation and bank change requests."""
from app.control import service
from app.control.db import control_session
from app.control.registry import reset_registry
from tests.saas_helpers import API, bearer, customers, login, site  # noqa: F401


def test_bank_change_follows_payroll_and_resignation_is_always_on(customers):
    with control_session() as session:
        service.set_modules(session, "alpha", {"payroll": False})
        session.commit()
    reset_registry()
    with site("alpha") as alpha:
        headers = bearer(login(alpha, "alpha").json()["access_token"])
        assert alpha.get(f"{API}/hr/bank-change-requests", headers=headers).status_code == 403
        assert alpha.get(f"{API}/me/bank-change-requests", headers=headers).status_code == 403
        assert alpha.get(f"{API}/resignations", headers=headers).status_code == 200
    with site("beta") as beta:
        headers = bearer(login(beta, "beta").json()["access_token"])
        assert beta.get(f"{API}/hr/bank-change-requests", headers=headers).status_code == 200
