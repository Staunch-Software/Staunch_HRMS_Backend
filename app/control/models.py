"""Control database: which customers exist, where their databases are and
which host names reach them. Holds no HR data. Has its own metadata and its
own migrations (alembic_control/), never mixed with customer databases."""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class ControlBase(DeclarativeBase):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ControlTenant(ControlBase):
    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    # Sealed with TENANCY_MASTER_KEY: the URL carries the database password.
    database_url_sealed: Mapped[str] = mapped_column(Text, nullable=False)
    # True only for the customer that owns the ICICI / Matrix / Outlook
    # settings still kept in .env (the original Staunch installation).
    env_integrations: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Kolkata")
    # Alembic revision of the customer database, written by provisioning and
    # the release runner. Requests to a customer behind the code get 503.
    schema_revision: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    provision_step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    deletion_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    plan: Mapped[str] = mapped_column(String(40), nullable=False, default="standard", server_default="standard")
    # The first HR login's temporary password after console provisioning,
    # sealed, until a provider user reveals it once.
    first_login_username: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    first_login_sealed: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow,
                                                 nullable=False)

    domains: Mapped[list["ControlTenantDomain"]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan", order_by="ControlTenantDomain.id")
    keys: Mapped[list["ControlTenantKey"]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan", order_by="ControlTenantKey.id")
    modules: Mapped[list["ControlTenantModule"]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan", order_by="ControlTenantModule.id")


class ControlTenantDomain(ControlBase):
    __tablename__ = "tenant_domains"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    host: Mapped[str] = mapped_column(String(253), unique=True, nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # "app" (HR app and portal) or "careers" (candidate portal; never primary).
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="app", server_default="app")
    # Only verified host names are routed. Names added by Staunch (command
    # line, provisioning) are verified at once; a customer's own domain is
    # verified when its DNS points at the server.
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    tenant: Mapped[ControlTenant] = relationship(back_populates="domains")


class ControlTenantKey(ControlBase):
    """A customer's field-encryption data key, sealed with the master key.
    The highest position encrypts new values; lower ones are kept only so
    older values can still be read (rotation). Deleting every key of a
    customer makes copies of its data in old backups unreadable."""
    __tablename__ = "tenant_keys"
    __table_args__ = (UniqueConstraint("tenant_id", "position", name="uq_tenant_keys_position"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    key_sealed: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    tenant: Mapped[ControlTenant] = relationship(back_populates="keys")


class ControlJobRun(ControlBase):
    """One background job run for one customer (worker service)."""
    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_slug: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    job: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class ControlTenantModule(ControlBase):
    """A module switched on or off for a customer. No row means the plan
    default: on."""
    __tablename__ = "tenant_modules"
    __table_args__ = (UniqueConstraint("tenant_id", "module", name="uq_tenant_modules_module"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    module: Mapped[str] = mapped_column(String(40), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    tenant: Mapped[ControlTenant] = relationship(back_populates="modules")


class ProviderUser(ControlBase):
    """A Staunch staff login for the provider console. Separate from every
    customer's logins. Two-factor (authenticator app) is required."""
    __tablename__ = "provider_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(150), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(150), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    totp_secret_sealed: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Last accepted 30-second step, so a code cannot be used twice.
    totp_last_step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    failed_login_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class ProviderAudit(ControlBase):
    """Every provider console action."""
    __tablename__ = "provider_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(150), nullable=False)
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    tenant_slug: Mapped[Optional[str]] = mapped_column(String(30), nullable=True, index=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class SupportGrant(ControlBase):
    """Time-boxed access of one staff member to one customer's site."""
    __tablename__ = "support_access"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    staff_username: Mapped[str] = mapped_column(String(150), nullable=False, index=True)
    staff_name: Mapped[str] = mapped_column(String(150), nullable=False)
    tenant_slug: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    allow_changes: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)


class ReleaseRun(ControlBase):
    """One run of the release runner (migrate every customer) from the console."""
    __tablename__ = "release_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_by: Mapped[str] = mapped_column(String(150), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    canary: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    target_revision: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # JSON list of {slug, ok, before, after, message}.
    results: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
