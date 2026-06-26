"""API request/response contracts."""
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from .models import RunStatus, StepStatus


class TicketInput(BaseModel):
    """A support ticket. The synthetic benchmark workload."""

    message: str = Field(..., min_length=1, description="Raw customer message text.")
    subject: str | None = None
    customer_id: str | None = None


class CreateRunRequest(BaseModel):
    workload: str = "support-triage"
    input: TicketInput


class StepResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    name: str
    status: StepStatus
    output: dict | None = None
    error: str | None = None
    attempts: int
    model: str | None = None
    tokens_in: int
    tokens_out: int
    duration_ms: int | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class RunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workload: str
    status: RunStatus
    input: dict
    output: dict | None = None
    error: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    steps: list[StepResponse] = []


class RunSummary(BaseModel):
    """Lightweight projection for list endpoints."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workload: str
    status: RunStatus
    created_at: datetime
    finished_at: datetime | None = None
