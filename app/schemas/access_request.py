from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class EmployeeOption(BaseModel):
    id: int
    employee_code: Optional[str] = None
    name: Optional[str] = None


class AccessRequestRow(BaseModel):
    # The one active employee whose registered email equals the request email.
    # Only a suggestion: HR must still select and confirm the employee.
    suggested_employee: Optional[EmployeeOption] = None
    id: int
    email: str
    auth_method: str
    status: str
    employee_id: Optional[int] = None
    employee_code: Optional[str] = None
    employee_name: Optional[str] = None
    employee_status: Optional[str] = None
    # A request is only created after the email OTP (or Microsoft sign-in) was verified.
    otp_verified: bool = True
    requested_at: datetime
    last_requested_at: Optional[datetime] = None
    decided_at: Optional[datetime] = None
    decided_by_username: Optional[str] = None
    decision_reason: Optional[str] = None


class AccessHistoryEntry(BaseModel):
    action: str
    summary: str
    actor_username: Optional[str] = None
    created_at: datetime


class AccessRequestDetail(AccessRequestRow):
    history: list[AccessHistoryEntry] = []


class AccessRequestList(BaseModel):
    items: list[AccessRequestRow]
    pending_count: int


class ApproveRequest(BaseModel):
    # Needed only when the email did not match exactly one employee.
    employee_id: Optional[int] = None


class DecisionRequest(BaseModel):
    reason: str = Field(max_length=500)
