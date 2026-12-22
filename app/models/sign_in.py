"""How this customer's people may sign in, edited on Settings > Sign-in.

Password sign-in is always available. Microsoft sign-in uses the customer's
own Microsoft Entra tenant and app registration; the IDs are public (the
browser needs them), so nothing here is secret.
"""
from typing import Optional

from sqlalchemy import Boolean, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class SignInSettings(Base, TimestampMixin):
    __tablename__ = "sign_in_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    microsoft_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    microsoft_tenant_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    microsoft_client_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    # Comma-separated. A Microsoft account on one of these is a work account that HR can approve.
    work_email_domains: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    email_code_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    guest_accounts_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
