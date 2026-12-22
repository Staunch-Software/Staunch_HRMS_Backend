from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

MIN_PASSWORD_LENGTH = 8


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: Optional[str] = None
    must_change_password: bool = False


class CurrentUserResponse(BaseModel):
    id: int
    username: str
    is_active: bool
    role: str
    employee_id: Optional[int] = None
    employee_name: Optional[str] = None
    employee_code: Optional[str] = None
    has_reports: bool = False
    has_direct_reports: bool = False
    must_change_password: bool = False
    last_login_at: Optional[datetime] = None
 # Set only for a Staunch support session: {staff, read_only, expires_at}.
    support: Optional[dict] = None
    auth_method: str = "password"

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class ChangePasswordResponse(BaseModel):
    success: bool = True
    access_token: str
    token_type: str = "bearer"

class MicrosoftTokenRequest(BaseModel):
    microsoft_access_token: str

class GuestInvitationRequest(BaseModel):
    email: str = Field(max_length=254)


class EmailOtpRequest(BaseModel):
    email: str = Field(max_length=254)


class EmailOtpRequestResponse(BaseModel):
    success: bool = True
    message: str
    resend_after_seconds: int


class EmailOtpVerifyRequest(BaseModel):
    email: str = Field(max_length=254)
    otp: str = Field(max_length=12)


class EmailOtpVerifyResponse(BaseModel):
    # approved | pending | rejected | revoked
    status: str
    message: str
    access_token: Optional[str] = None
    token_type: str = "bearer"
    role: Optional[str] = None
    must_change_password: bool = False


class GuestInvitationResponse(BaseModel):
    success: bool = True
    message: str