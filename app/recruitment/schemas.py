from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
Experience = Annotated[Decimal, Field(ge=0, le=80, decimal_places=1)]
RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
Headcount = Annotated[int, Field(ge=1, le=10000)]
Currency = Annotated[str, StringConstraints(to_upper=True, pattern=r"^[A-Za-z]{3}$")]
EmploymentType = Literal["FULL_TIME", "PART_TIME", "CONTRACT", "TEMPORARY", "INTERNSHIP"]


class RecruitmentTenantRead(BaseModel):
    id: int
    name: str
    role: str


class RecruitmentChoice(BaseModel):
    id: int
    name: str


class RecruitmentDepartmentRead(RecruitmentChoice):
    designations: list[RecruitmentChoice]


class RequestValues(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    department_id: int = Field(gt=0)
    designation_id: int = Field(gt=0)
    replaces_employee_id: int | None = Field(None, gt=0)
    headcount: Headcount
    request_type: Literal["NEW", "REPLACEMENT"]
    employment_type: EmploymentType
    work_location: Label
    currency: Currency
    annual_budget: Money
    salary_min: Money
    salary_max: Money
    target_join_date: date
    justification: RequiredText
    qualifications: OptionalText = ""
    experience_min: Experience = Decimal("0")
    experience_max: Experience = Decimal("0")
    skills: OptionalText = ""

    @model_validator(mode="after")
    def validate_ranges(self):
        if self.salary_max < self.salary_min or self.experience_max < self.experience_min:
            raise ValueError("Set the maximum salary and experience at or above the minimum.")
        if self.salary_min * self.headcount > self.annual_budget:
            raise ValueError("The annual budget must cover the minimum annual salary for every opening.")
        if self.request_type == "NEW" and self.replaces_employee_id:
            raise ValueError("A new hire cannot reference a replacement employee.")
        return self


class RequestUpdate(RequestValues):
    version: int = Field(gt=0)


class VersionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(gt=0)


class RequestAction(VersionInput):
    action: Literal["CANCEL", "REOPEN", "AMEND"]
    reason: RequiredText
    headcount: Headcount | None = None
    annual_budget: Money | None = None


class DecisionInput(VersionInput):
    decision: Literal["APPROVED", "RETURNED", "REJECTED"]
    reason: OptionalText = ""

    @model_validator(mode="after")
    def require_reason(self):
        if self.decision != "APPROVED" and not self.reason:
            raise ValueError("Enter a reason when returning or rejecting a hiring request.")
        return self


class HiringApprovalRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    revision: int
    sequence: int
    role: str
    policy_version: int
    decision: str | None
    reason: str | None
    decided_at: datetime | None


class RequestRead(RequestValues):
    id: int
    code: str
    department_name: str
    designation_name: str
    hiring_manager_name: str
    replacement_employee_name: str | None
    status: str
    revision: int
    version: int
    approved_revision: int | None
    can_cancel: bool
    can_reopen: bool
    can_amend: bool
    can_edit: bool
    can_submit: bool
    can_decide: bool
    can_create_opening: bool
    approvals: list[HiringApprovalRead]
    allocated_count: int
    allocated_budget: Decimal


class RequestPage(BaseModel):
    items: list[RequestRead]
    total: int


class OpeningValues(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    title: Label
    description: RequiredText
    city: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    country: Annotated[str, StringConstraints(to_upper=True, pattern=r"^[A-Za-z]{2}$")]
    workplace_type: Literal["ONSITE", "HYBRID", "REMOTE"]
    employment_type: EmploymentType
    salary_min: Money
    salary_max: Money
    experience_min: Experience
    experience_max: Experience
    skills: OptionalText = ""
    qualifications: OptionalText = ""
    benefits: OptionalText = ""
    deadline: date
    visibility: Literal["INTERNAL", "PUBLIC"]

    @model_validator(mode="after")
    def validate_ranges(self):
        if self.salary_max < self.salary_min or self.experience_max < self.experience_min:
            raise ValueError("Set the maximum salary and experience at or above the minimum.")
        return self


class OpeningCreate(OpeningValues):
    request_id: int = Field(gt=0)
    request_version: int = Field(gt=0)
    target_count: Headcount
    slug: Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=100)]


class OpeningRead(OpeningValues):
    id: int
    code: str
    slug: str
    request_id: int
    request_revision: int
    target_count: int
    filled_count: int
    currency: str
    version: int
    status: str


class OpeningPage(BaseModel):
    items: list[OpeningRead]
    total: int
