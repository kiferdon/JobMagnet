"""Versioned operational event with no source content or credentials."""

from datetime import datetime
from typing import Annotated

from pydantic import Field, field_validator, model_validator

from .base import WireModel, utc_timestamp

READER_SCAN_ROUTE = "incident.telegram-scans.changed"
ErrorCode = Annotated[str, Field(pattern=r"^[a-z0-9_]{1,80}$")]


class ReaderScanIncident(WireModel):
    started_at: datetime
    stalled_sources: int = Field(ge=0)
    total_sources: int = Field(ge=0)
    oldest_scan_at: datetime | None = None
    retry_at: datetime | None = None
    wait_seconds: int | None = Field(default=None, ge=0)
    codes: list[ErrorCode] = Field(default_factory=list, max_length=20)

    @field_validator("started_at", "oldest_scan_at", "retry_at")
    @classmethod
    def aware(cls, value):
        return utc_timestamp(value) if value is not None else None

    @model_validator(mode="after")
    def valid_counts(self):
        if self.stalled_sources > self.total_sources:
            raise ValueError("stalled sources exceed total sources")
        return self
