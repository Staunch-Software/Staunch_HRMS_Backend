"""Recruitment lifecycle records. Child records inherit company scope through their parent."""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (JSON, DateTime, ForeignKey, ForeignKeyConstraint, Index,
                        LargeBinary, Numeric, String, UniqueConstraint, text)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedString
from app.models.base import Base, TimestampMixin


class CompanySettings(Base, TimestampMixin):
    __tablename__ = "rec_settings"
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"), primary_key=True)
    version: Mapped[int] = mapped_column(default=1)
    active: Mapped[bool] = mapped_column(default=False)
    domain: Mapped[str | None] = mapped_column(String(253), unique=True)
    domain_nonce: Mapped[str | None]
    verified_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    config: Mapped[dict] = mapped_column(JSON)
    __mapper_args__ = {"version_id_col": version}


class Publication(Base, TimestampMixin):
    __tablename__ = "rec_publications"
    opening_id: Mapped[int] = mapped_column(ForeignKey("rec_openings.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(default=1)
    confirmed_spend: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    spend_currency: Mapped[str | None] = mapped_column(String(3))
    approved_version: Mapped[int | None]
    pending_version: Mapped[int | None]
    maker_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    approver_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __mapper_args__ = {"version_id_col": revision}


class FormVersion(Base, TimestampMixin):
    __tablename__ = "rec_application_forms"
    __table_args__ = (ForeignKeyConstraint(["opening_id", "version"],
        ["rec_opening_versions.opening_id", "rec_opening_versions.version"]),)
    opening_id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    questions: Mapped[list] = mapped_column(JSON)
    decision: Mapped[str | None]
    reason: Mapped[str | None]
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id"))


class Posting(Base, TimestampMixin):
    __tablename__ = "rec_channel_postings"
    __table_args__ = (UniqueConstraint("opening_id", "channel"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    opening_id: Mapped[int] = mapped_column(ForeignKey("rec_openings.id"), index=True)
    channel: Mapped[str] = mapped_column(String(30))
    tracking_key: Mapped[str] = mapped_column(String(64), unique=True)
    desired: Mapped[str]
    confirmed: Mapped[str]
    external_url: Mapped[str | None]
    external_id: Mapped[str | None]
    version: Mapped[int]


class Candidate(Base, TimestampMixin):
    __tablename__ = "rec_candidates"
    __table_args__ = (UniqueConstraint("tenant_id", "id"),
                      UniqueConstraint("tenant_id", "email_key"),
                      UniqueConstraint("tenant_id", "mobile_key"))
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"), index=True)
    name: Mapped[str] = mapped_column(EncryptedString)
    email: Mapped[str | None] = mapped_column(EncryptedString)
    mobile: Mapped[str | None] = mapped_column(EncryptedString)
    email_key: Mapped[str | None] = mapped_column(String(64))
    mobile_key: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[str] = mapped_column(EncryptedString)
    hold: Mapped[bool] = mapped_column(default=False)
    erased: Mapped[bool] = mapped_column(default=False)
    version: Mapped[int] = mapped_column(default=1)
    __mapper_args__ = {"version_id_col": version}


class Application(Base, TimestampMixin):
    __tablename__ = "rec_applications"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "candidate_id"], ["rec_candidates.tenant_id", "rec_candidates.id"]),
        ForeignKeyConstraint(["tenant_id", "opening_id"], ["rec_openings.tenant_id", "rec_openings.id"]),
        Index("uq_rec_active_application", "tenant_id", "candidate_id", "opening_id", unique=True,
              postgresql_where=text("active"), sqlite_where=text("active = 1")),
        Index("ix_rec_pipeline", "tenant_id", "opening_id", "stage"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int]
    candidate_id: Mapped[int]
    opening_id: Mapped[int]
    stage: Mapped[str] = mapped_column(default="APPLIED")
    active: Mapped[bool] = mapped_column(default=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    first_source: Mapped[str]
    version: Mapped[int] = mapped_column(default=1)
    interview_plan: Mapped[list | None] = mapped_column(JSON)
    pipeline: Mapped[list] = mapped_column(JSON)
    __mapper_args__ = {"version_id_col": version}


class Submission(Base, TimestampMixin):
    __tablename__ = "rec_submissions"
    __table_args__ = (UniqueConstraint("tenant_id", "operation_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"), index=True)
    operation_key: Mapped[str]
    application_id: Mapped[int | None] = mapped_column(ForeignKey("rec_applications.id"), index=True)
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey("rec_candidates.id"), index=True)
    opening_id: Mapped[int | None] = mapped_column(ForeignKey("rec_openings.id"))
    opening_version: Mapped[int | None]
    channel: Mapped[str]
    source: Mapped[str]
    consent_version: Mapped[int | None]
    status: Mapped[str]
    payload: Mapped[str] = mapped_column(EncryptedString)


class ImportBatch(Base, TimestampMixin):
    __tablename__ = "rec_import_batches"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    rows: Mapped[str] = mapped_column(EncryptedString)
    result: Mapped[dict | None] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Activity(Base, TimestampMixin):
    __tablename__ = "rec_events"
    __table_args__ = (Index("ix_rec_activity", "tenant_id", "kind", "object_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"))
    kind: Mapped[str]
    object_id: Mapped[int]
    action: Mapped[str]
    reason: Mapped[str | None] = mapped_column(EncryptedString)
    event_key: Mapped[str | None] = mapped_column(unique=True)


class Interview(Base, TimestampMixin):
    __tablename__ = "rec_interviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("rec_applications.id"), index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    zone: Mapped[str]
    mode: Mapped[str]
    location: Mapped[str] = mapped_column(EncryptedString)
    title: Mapped[str]
    round_number: Mapped[int | None]
    rating_max: Mapped[int | None]
    criteria: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(default="SCHEDULED")
    version: Mapped[int] = mapped_column(default=1)
    __mapper_args__ = {"version_id_col": version}


class Assignment(Base, TimestampMixin):
    __tablename__ = "rec_interview_assignments"
    interview_id: Mapped[int] = mapped_column(ForeignKey("rec_interviews.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"), primary_key=True, index=True)
    revisions: Mapped[str | None] = mapped_column(EncryptedString)
    feedback: Mapped[str | None] = mapped_column(EncryptedString)


class Offer(Base, TimestampMixin):
    __tablename__ = "rec_offers"
    __table_args__ = (UniqueConstraint("application_id", "revision"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("rec_applications.id"), index=True)
    revision: Mapped[int]
    maker_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    approver_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    status: Mapped[str]
    pay_group_id: Mapped[int] = mapped_column(ForeignKey("pay_groups.id"))
    approval_route: Mapped[list | None] = mapped_column(JSON)
    annual_ctc: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    joining_date: Mapped[date]
    expires_on: Mapped[date]
    snapshot: Mapped[str] = mapped_column(EncryptedString)
    letter: Mapped[bytes | None] = mapped_column(LargeBinary)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(default=1)
    __mapper_args__ = {"version_id_col": version}


class Prejoin(Base, TimestampMixin):
    __tablename__ = "rec_prejoin"
    id: Mapped[int] = mapped_column(primary_key=True)
    offer_id: Mapped[int] = mapped_column(ForeignKey("rec_offers.id"), unique=True)
    status: Mapped[str] = mapped_column(default="INVITED")
    notice: Mapped[str] = mapped_column(EncryptedString)
    email_key: Mapped[str]
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checklist: Mapped[list] = mapped_column(JSON)
    optional_documents: Mapped[list | None] = mapped_column(JSON)
    draft: Mapped[str] = mapped_column(EncryptedString, default="{}")
    reviews: Mapped[str] = mapped_column(EncryptedString, default="{}")
    token_hash: Mapped[str | None] = mapped_column(unique=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    otp_hash: Mapped[str | None]
    otp_expires: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(default=0)
    session_hash: Mapped[str | None] = mapped_column(unique=True)
    session_expires: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    employee_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id"), unique=True)
    planned_date: Mapped[date]
    version: Mapped[int] = mapped_column(default=1)
    __mapper_args__ = {"version_id_col": version}


class Document(Base, TimestampMixin):
    __tablename__ = "rec_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"), index=True)
    submission_id: Mapped[int | None] = mapped_column(ForeignKey("rec_submissions.id"), index=True)
    prejoin_id: Mapped[int | None] = mapped_column(ForeignKey("rec_prejoin.id"), index=True)
    employee_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id"))
    field: Mapped[str]
    mime: Mapped[str]
    digest: Mapped[str]
    storage_key: Mapped[str | None] = mapped_column(String(64))
    content: Mapped[bytes] = mapped_column(LargeBinary)
    status: Mapped[str] = mapped_column(default="QUARANTINE")


class RateLimit(Base):
    __tablename__ = "rec_rate_limits"
    key: Mapped[str] = mapped_column(primary_key=True)
    started: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    count: Mapped[int]


class Dispatch(Base, TimestampMixin):
    """Encrypted payload for deferred mail. The HRMS outbox stores only a reference."""
    __tablename__ = "rec_dispatches"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"))
    payload: Mapped[str] = mapped_column(EncryptedString)
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey("rec_candidates.id"))
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BoardOperation(Base, TimestampMixin):
    """Transactional job-board outbox, one stable identifier across retries."""
    __tablename__ = "rec_board_operations"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"), index=True)
    opening_id: Mapped[int] = mapped_column(ForeignKey("rec_openings.id"))
    posting_id: Mapped[int] = mapped_column(ForeignKey("rec_channel_postings.id"), index=True)
    operation_key: Mapped[str] = mapped_column(unique=True)
    channel: Mapped[str]
    account: Mapped[str] = mapped_column(EncryptedString)
    authorized_by: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id"))
    version: Mapped[int]
    action: Mapped[str]
    state: Mapped[str] = mapped_column(default="QUEUED")
    next_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    lease: Mapped[str | None]
    error: Mapped[str | None]
    correlation: Mapped[str | None] = mapped_column(EncryptedString)
