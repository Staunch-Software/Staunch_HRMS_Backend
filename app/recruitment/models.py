from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean, CheckConstraint, Date, DateTime, ForeignKey, ForeignKeyConstraint,
    Index, Numeric, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class RecruitmentTenant(Base, TimestampMixin):
    __tablename__ = "rec_tenants"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    name: Mapped[str] = mapped_column(String(150))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    approval_chain: Mapped[str] = mapped_column(String(20))
    policy_version: Mapped[int] = mapped_column(default=1)
    manager_approver_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id"))
    hr_approver_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    finance_approver_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id"))


class RecruitmentMember(Base, TimestampMixin):
    __tablename__ = "rec_members"
    __table_args__ = (Index("ix_rec_members_user", "user_id"),)

    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), primary_key=True)
    role: Mapped[str] = mapped_column(String(20))


class RecruitmentDepartment(Base):
    __tablename__ = "rec_departments"
    __table_args__ = (UniqueConstraint("tenant_id", "department_id", name="uq_rec_departments_tenant_department"),)

    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id"), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"))


class HiringRequest(Base, TimestampMixin):
    __tablename__ = "rec_hiring_requests"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_rec_requests_tenant_id"),
        Index("ix_rec_requests_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("rec_tenants.id"))
    requester_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    approved_revision: Mapped[int | None]
    status: Mapped[str] = mapped_column(String(20), default="DRAFT")
    revision: Mapped[int] = mapped_column(default=1)
    version: Mapped[int] = mapped_column(default=1)
    __mapper_args__ = {"version_id_col": version, "version_id_generator": False}


class HiringRequestVersion(Base, TimestampMixin):
    __tablename__ = "rec_hiring_request_versions"
    __table_args__ = (
        ForeignKeyConstraint(("tenant_id", "request_id"), ("rec_hiring_requests.tenant_id", "rec_hiring_requests.id")),
        ForeignKeyConstraint(("tenant_id", "department_id"), ("rec_departments.tenant_id", "rec_departments.department_id")),
        CheckConstraint("headcount > 0 AND salary_min >= 0 AND salary_max >= salary_min", name="ck_rec_request_range"),
    )

    request_id: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int]
    department_id: Mapped[int]
    designation_id: Mapped[int] = mapped_column(ForeignKey("designations.id"))
    hiring_manager_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    # Employee Master permits hard deletion. Keep the approved replacement
    # identity as it appeared on this revision.
    replaces_employee_id: Mapped[int | None]
    department_name: Mapped[str] = mapped_column(String(150))
    designation_name: Mapped[str] = mapped_column(String(150))
    hiring_manager_name: Mapped[str] = mapped_column(String(310))
    author_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id"))
    replacement_employee_name: Mapped[str | None] = mapped_column(String(310))
    headcount: Mapped[int]
    request_type: Mapped[str] = mapped_column(String(20))
    employment_type: Mapped[str] = mapped_column(String(30))
    work_location: Mapped[str] = mapped_column(String(150))
    currency: Mapped[str] = mapped_column(String(3))
    annual_budget: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    salary_min: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    salary_max: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    target_join_date: Mapped[date] = mapped_column(Date)
    justification: Mapped[str] = mapped_column(Text)
    qualifications: Mapped[str] = mapped_column(Text)
    experience_min: Mapped[Decimal] = mapped_column(Numeric(4, 1))
    experience_max: Mapped[Decimal] = mapped_column(Numeric(4, 1))
    skills: Mapped[str] = mapped_column(Text)


class HiringApproval(Base, TimestampMixin):
    __tablename__ = "rec_hiring_approvals"
    __table_args__ = (
        ForeignKeyConstraint(("request_id", "revision"), ("rec_hiring_request_versions.request_id", "rec_hiring_request_versions.revision")),
        Index("ix_rec_approvals_actor", "approver_id", "request_id"),
    )

    request_id: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    sequence: Mapped[int] = mapped_column(primary_key=True)
    approver_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    role: Mapped[str] = mapped_column(String(20))
    policy_version: Mapped[int]
    decision: Mapped[str | None] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Opening(Base, TimestampMixin):
    __tablename__ = "rec_openings"
    __table_args__ = (
        ForeignKeyConstraint(("tenant_id", "request_id"), ("rec_hiring_requests.tenant_id", "rec_hiring_requests.id")),
        ForeignKeyConstraint(("request_id", "request_revision"), ("rec_hiring_request_versions.request_id", "rec_hiring_request_versions.revision")),
        UniqueConstraint("tenant_id", "slug", name="uq_rec_openings_tenant_slug"),
        Index("uq_rec_opening_identity", "tenant_id", "id", unique=True),
        Index("ix_rec_openings_request", "request_id"),
        CheckConstraint("target_count > 0 AND filled_count >= 0 AND filled_count <= target_count", name="ck_rec_openings_counts"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int]
    request_id: Mapped[int]
    request_revision: Mapped[int]
    assigned_recruiter_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id"))
    slug: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="DRAFT")
    target_count: Mapped[int]
    filled_count: Mapped[int] = mapped_column(default=0)
    current_version: Mapped[int] = mapped_column(default=1)


class OpeningVersion(Base, TimestampMixin):
    __tablename__ = "rec_opening_versions"
    __table_args__ = (
        CheckConstraint("salary_min >= 0 AND salary_max >= salary_min", name="ck_rec_opening_salary"),
    )

    opening_id: Mapped[int] = mapped_column(ForeignKey("rec_openings.id"), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    target_count: Mapped[int | None]
    title: Mapped[str] = mapped_column(String(150))
    description: Mapped[str] = mapped_column(Text)
    city: Mapped[str] = mapped_column(String(100))
    country: Mapped[str] = mapped_column(String(2))
    workplace_type: Mapped[str] = mapped_column(String(20))
    employment_type: Mapped[str] = mapped_column(String(30))
    currency: Mapped[str] = mapped_column(String(3))
    salary_min: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    salary_max: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    experience_min: Mapped[Decimal] = mapped_column(Numeric(4, 1))
    experience_max: Mapped[Decimal] = mapped_column(Numeric(4, 1))
    skills: Mapped[str] = mapped_column(Text)
    qualifications: Mapped[str] = mapped_column(Text)
    benefits: Mapped[str] = mapped_column(Text)
    deadline: Mapped[date] = mapped_column(Date)
    visibility: Mapped[str] = mapped_column(String(20))
