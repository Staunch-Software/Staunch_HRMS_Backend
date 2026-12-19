from typing import Optional

from pydantic import BaseModel, Field


class CertificateInfo(BaseModel):
    subject: str
    valid_until: Optional[str] = None
    fingerprint: Optional[str] = None


class BankIntegrationRead(BaseModel):
    enabled: bool = False
    corp_id: Optional[str] = None
    user_id: Optional[str] = None
    aggr_id: Optional[str] = None
    aggr_name: Optional[str] = None
    urn: Optional[str] = None
    base_url: Optional[str] = None
    encryption_enabled: bool = False
    callback_allowed_ips: Optional[str] = None
    has_api_key: bool = False
    has_private_key: bool = False
    has_callback_token: bool = False
    bank_certificate: Optional[CertificateInfo] = None
    client_certificate: Optional[CertificateInfo] = None


class BankIntegrationUpdate(BaseModel):
    enabled: bool = False
    corp_id: Optional[str] = Field(None, max_length=100)
    user_id: Optional[str] = Field(None, max_length=100)
    aggr_id: Optional[str] = Field(None, max_length=100)
    aggr_name: Optional[str] = Field(None, max_length=200)
    urn: Optional[str] = Field(None, max_length=200)
    base_url: Optional[str] = Field(None, max_length=300)
    encryption_enabled: bool = False
    callback_allowed_ips: Optional[str] = Field(None, max_length=500)
    # None keeps the saved value; "" clears it.
    api_key: Optional[str] = Field(None, max_length=500)
    bank_certificate: Optional[str] = Field(None, max_length=20000)


class GenerateKeysRequest(BaseModel):
    common_name: Optional[str] = Field(None, max_length=64)
    replace: bool = False


class GeneratedKeysRead(BaseModel):
    certificate_pem: str
    fingerprint: str
    valid_until: str


class CallbackTokenRead(BaseModel):
    callback_url: str


class AttendanceIntegrationRead(BaseModel):
    enabled: bool = False
    base_url: Optional[str] = None
    username: Optional[str] = None
    timeout_seconds: float = 30.0
    has_password: bool = False


class AttendanceIntegrationUpdate(BaseModel):
    enabled: bool = False
    base_url: Optional[str] = Field(None, max_length=300)
    username: Optional[str] = Field(None, max_length=150)
    timeout_seconds: float = Field(30.0, ge=5, le=120)
    password: Optional[str] = Field(None, max_length=500)


class AttendanceTestResult(BaseModel):
    ok: bool
    records: Optional[int] = None
    message: str


class OutlookIntegrationRead(BaseModel):
    enabled: bool = False
    directory_id: Optional[str] = None
    client_id: Optional[str] = None
    has_client_secret: bool = False


class OutlookIntegrationUpdate(BaseModel):
    enabled: bool = False
    directory_id: Optional[str] = Field(None, max_length=100)
    client_id: Optional[str] = Field(None, max_length=100)
    client_secret: Optional[str] = Field(None, max_length=500)


class ServerDefaults(BaseModel):
    """Which integrations the server's own settings (.env) already provide
    for this customer while its own settings are switched off."""
    bank: bool = False
    attendance: bool = False
    outlook: bool = False


class IntegrationsRead(BaseModel):
    bank: BankIntegrationRead
    attendance: AttendanceIntegrationRead
    outlook: OutlookIntegrationRead
    server_defaults: ServerDefaults
    callback_url_hint: str
