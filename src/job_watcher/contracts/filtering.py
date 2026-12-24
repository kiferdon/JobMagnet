"""Processing decisions are distinct from a vacancy assessment."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from .base import WireModel, utc_timestamp


class ProcessingDecision(WireModel):
    vacancy_id: UUID
    sequence: int = Field(gt=0)
    through_version: int = Field(ge=0)
    invalidated_through: int = Field(default=-1, ge=-1)
    state: Literal["ready", "pending", "locally_filtered", "screened_out"]
    reason: str = Field(min_length=1, max_length=200)
    decided_at: datetime

    @field_validator("decided_at")
    @classmethod
    def aware(cls, value):
        return utc_timestamp(value)

    @model_validator(mode="after")
    def bounded_invalidation(self):
        if self.invalidated_through > self.through_version:
            raise ValueError("invalidation cannot exceed the known vacancy version")
        return self
