import pytest

import app.api.v1.auth as auth_api
from tests.sign_in_helpers import enable_sign_in


@pytest.fixture(autouse=True)
def _sign_in_on(db_session):
    enable_sign_in(db_session)


MOCK_CLAIMS = {
    "tid": "11111111-1111-1111-1111-111111111111",
    "oid": "22222222-2222-2222-2222-222222222222",
}


def mock_microsoft_token(monkeypatch):
    monkeypatch.setattr(
        auth_api,
        "validate_microsoft_access_token",
        lambda token, config: MOCK_CLAIMS,
    )


def test_microsoft_account_link_success(client, seeded_admin, monkeypatch):
    mock_microsoft_token(monkeypatch)

    response = client.post(
        "/api/v1/auth/microsoft/link",
        json={"microsoft_access_token": "mock-token"},
    )

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert seeded_admin.microsoft_tenant_id == MOCK_CLAIMS["tid"]
    assert seeded_admin.microsoft_object_id == MOCK_CLAIMS["oid"]



def test_microsoft_login_success(client, seeded_admin, db_session, monkeypatch):
    seeded_admin.microsoft_tenant_id = MOCK_CLAIMS["tid"]
    seeded_admin.microsoft_object_id = MOCK_CLAIMS["oid"]

    db_session.commit()

    mock_microsoft_token(monkeypatch)

    response = client.post(
        "/api/v1/auth/microsoft/login",
        json={"microsoft_access_token": "mock-token"},
    )

    assert response.status_code == 200
    assert "access_token" in response.json()
    assert response.json()["role"] == seeded_admin.role

    seeded_admin.microsoft_tenant_id = MOCK_CLAIMS["tid"]
    seeded_admin.microsoft_object_id = MOCK_CLAIMS["oid"]

    mock_microsoft_token(monkeypatch)

    response = client.post(
        "/api/v1/auth/microsoft/login",
        json={"microsoft_access_token": "mock-token"},
    )

    assert response.status_code == 200
    assert "access_token" in response.json()
    assert response.json()["role"] == seeded_admin.role


def test_microsoft_login_rejects_unlinked_account(
    client, seeded_admin, monkeypatch
):
    mock_microsoft_token(monkeypatch)

    response = client.post(
        "/api/v1/auth/microsoft/login",
        json={"microsoft_access_token": "mock-token"},
    )

    assert response.status_code == 403
    assert "not linked" in response.json()["detail"]
