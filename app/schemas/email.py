import re
from datetime import datetime
from typing import Annotated, Literal, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

Security = Literal["STARTTLS", "SSL", "NONE"]
_EMAIL_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")


def _check_email(value: str) -> str:
    value = value.strip()
    if len(value) > 255 or not _EMAIL_RE.match(value):
        raise ValueError("Enter a valid email address")
    return value


EmailStr = Annotated[str, AfterValidator(_check_email)]


def _blank_to_none(value):
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


class EmailSettingsFields(BaseModel):
    enabled: bool = False
    host: str = Field("smtp.office365.com", min_length=1, max_length=200)
    port: int = Field(587, ge=1, le=65535)
    security: Security = "STARTTLS"
    username: Optional[str] = Field(None, max_length=255)
    from_address: Optional[EmailStr] = None
    from_name: Optional[str] = Field("Staunch HRMS", max_length=150)
    reply_to: Optional[EmailStr] = None
    notify_request_submitted: bool = True
    notify_request_decided: bool = True
    payslip_on_release: bool = False
    manager_daily_reminder: bool = True
    reminder_time: str = Field("09:30", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    hr_daily_summary: bool = True

    @field_validator("username", "from_address", "from_name", "reply_to", mode="before")
    @classmethod
    def _strip(cls, value):
        return _blank_to_none(value)

    @field_validator("host", mode="before")
    @classmethod
    def _strip_host(cls, value):
        return value.strip() if isinstance(value, str) else value


class EmailSettingsUpdate(EmailSettingsFields):
    # None keeps the saved password; "" clears it.
    password: Optional[str] = Field(None, max_length=500)


class EmailSettingsRead(EmailSettingsFields):
    model_config = ConfigDict(from_attributes=True)

    has_password: bool = False
    app_base_url: str
    last_manager_reminder_on: Optional[str] = None
    last_hr_summary_on: Optional[str] = None
    updated_at: Optional[datetime] = None


class TestEmailRequest(BaseModel):
    to: EmailStr


class TestEmailResult(BaseModel):
    ok: bool
    message: str
    message_id: Optional[int] = None


class EmailMessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    to_address: str
    cc: Optional[str] = None
    subject: str
    status: str
    attempts: int
    last_error: Optional[str] = None
    category: Optional[str] = None
    sender_address: Optional[str] = None
    related_type: Optional[str] = None
    related_id: Optional[str] = None
    employee_id: Optional[int] = None
    has_attachment: bool = False
    created_at: datetime
    sent_at: Optional[datetime] = None


class EmailMessageList(BaseModel):
    items: list[EmailMessageRead]
    total: int
    counts: dict[str, int]


class RetryResult(BaseModel):
    retried: int


class PayslipEmailRequest(BaseModel):
    employee_ids: Optional[list[int]] = None


class PayslipEmailPerson(BaseModel):
    employee_id: int
    employee_code: Optional[str] = None
    employee_name: Optional[str] = None


class PayslipEmailSummary(BaseModel):
    run_id: int
    released: bool
    email_enabled: bool
    total: int
    with_email: int
    without_email: list[PayslipEmailPerson]
    queued: int
    sent: int
    failed: int


class PayslipEmailResult(BaseModel):
    queued: int
    skipped: int
    without_email: list[PayslipEmailPerson]


class SenderFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: EmailStr
    display_name: str = Field(min_length=1, max_length=150)
    use_for_direct: bool = False

    @field_validator("display_name", mode="before")
    @classmethod
    def _strip_name(cls, value):
        return value.strip() if isinstance(value, str) else value


class SenderRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    address: str
    display_name: str
    use_for_direct: bool
    queued: int = 0


class MainSender(BaseModel):
    address: str
    name: Optional[str] = None


class SenderList(BaseModel):
    main: Optional[MainSender] = None
    senders: list[SenderRead]
    auth_mode: str
    max_senders: int


class SenderOption(BaseModel):
    # None for the main mailbox.
    id: Optional[int] = None
    address: str
    name: Optional[str] = None


class ComposeOptions(BaseModel):
    email_enabled: bool
    senders: list[SenderOption]
    direct_sender: Optional[SenderOption] = None


class SendEmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["ANNOUNCEMENT", "DIRECT"]
    audience: Literal["ALL", "DEPARTMENT", "LOCATION", "EMPLOYEES"] = "EMPLOYEES"
    department_id: Optional[int] = None
    work_location_id: Optional[int] = None
    employee_ids: list[int] = Field(default_factory=list, max_length=5000)
    # Announcements only; None is the main mailbox.
    sender_id: Optional[int] = None
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=10000)
    # Count the recipients without queuing anything.
    dry_run: bool = False

    @field_validator("subject", "body", mode="before")
    @classmethod
    def _strip_text(cls, value):
        return value.strip() if isinstance(value, str) else value


class SendEmailResult(BaseModel):
    dry_run: bool
    recipients: int
    queued: int
    without_email: list[PayslipEmailPerson]
    without_email_count: int
    sender: SenderOption
