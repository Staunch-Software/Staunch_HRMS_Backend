from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class SignInSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    microsoft_enabled: bool = False
    microsoft_tenant_id: Optional[str] = Field(None, max_length=36)
    microsoft_client_id: Optional[str] = Field(None, max_length=36)
    work_email_domains: list[str] = Field(default_factory=list, max_length=10)
    email_code_enabled: bool = False
    guest_accounts_enabled: bool = False


class SignInSettingsRead(BaseModel):
    microsoft_enabled: bool
    microsoft_tenant_id: Optional[str] = None
    microsoft_client_id: Optional[str] = None
    work_email_domains: list[str]
    email_code_enabled: bool
    guest_accounts_enabled: bool
    # Setup help for the customer's Microsoft app registration.
    redirect_uri: Optional[str] = None
    api_scope: Optional[str] = None
    outlook_connected: bool
    updated_by: Optional[str] = None
