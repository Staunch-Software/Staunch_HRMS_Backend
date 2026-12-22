"""Switches this test customer's sign-in options on (Settings > Sign-in)."""
from app.models.sign_in import SignInSettings
from app.services import sign_in

TENANT_ID = "11111111-1111-1111-1111-111111111111"
CLIENT_ID = "55555555-5555-5555-5555-555555555555"


def enable_sign_in(db, *, microsoft=True, email_code=True, guest_accounts=True, domains="staunchtec.com",
                   tenant_id=TENANT_ID, client_id=CLIENT_ID) -> SignInSettings:
    row = sign_in.ensure(db)
    row.microsoft_enabled, row.microsoft_tenant_id, row.microsoft_client_id = microsoft, tenant_id, client_id
    row.email_code_enabled, row.guest_accounts_enabled = email_code, guest_accounts
    row.work_email_domains = domains
    db.commit()
    return row
