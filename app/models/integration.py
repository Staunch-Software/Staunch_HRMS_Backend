"""Per-customer integration settings, edited on Settings > Integrations.

One row per integration. While a row is enabled it replaces the matching
.env settings for this customer (see app.core.tenancy.integration_settings);
secrets are encrypted with the customer's data key and never sent back to
the browser.
"""
from typing import Optional

from sqlalchemy import Boolean, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedString
from app.models.base import Base, TimestampMixin


class BankIntegration(Base, TimestampMixin):
    __tablename__ = "bank_integrations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    api_key: Mapped[Optional[str]] = mapped_column(EncryptedString, nullable=True)
    corp_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    user_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    aggr_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    aggr_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    urn: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    base_url: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    encryption_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    bank_certificate_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    client_certificate_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    client_private_key_pem: Mapped[Optional[str]] = mapped_column(EncryptedString, nullable=True)
    callback_token: Mapped[Optional[str]] = mapped_column(EncryptedString, nullable=True)
    callback_allowed_ips: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)


class AttendanceIntegration(Base, TimestampMixin):
    __tablename__ = "attendance_integrations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    base_url: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    username: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    password: Mapped[Optional[str]] = mapped_column(EncryptedString, nullable=True)
    timeout_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=30.0)
    updated_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)


class OutlookIntegration(Base, TimestampMixin):
    """Microsoft 365 OAuth2 for sending email (Entra app registration)."""
    __tablename__ = "outlook_integrations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    directory_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    client_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    client_secret: Mapped[Optional[str]] = mapped_column(EncryptedString, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
