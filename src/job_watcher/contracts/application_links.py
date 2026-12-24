"""Owner-scoped request/result for a canonical vacancy's application destination."""

from datetime import datetime
from typing import Literal
from uuid import UUID
from pydantic import Field, field_validator, model_validator
from .base import WireModel, utc_timestamp
from .company import public_web_url


class ApplicationLinkRequest(WireModel):
    request_id: UUID
    owner_id: str = Field(min_length=1, max_length=100)
    vacancy_id: UUID
    vacancy_version: int = Field(gt=0)
    canonical_url: str
    requested_at: datetime

    @field_validator("canonical_url")
    @classmethod
    def canonical(cls, value):
        from job_watcher.web_reader.hirify_normalization import hirify_job_id

        if hirify_job_id(value) is None:
            raise ValueError("Hirify identity required")
        return value

    @field_validator("requested_at")
    @classmethod
    def timestamp(cls, value):
        return utc_timestamp(value)


class ApplicationLinkResolved(ApplicationLinkRequest):
    status: Literal["resolved", "unavailable", "quota", "access", "uncertain"]
    destination_url: str | None = None
    contact_text: str | None = Field(default=None, max_length=1500, repr=False)
    error_code: str | None = Field(default=None, max_length=100)

    @field_validator("destination_url")
    @classmethod
    def public(cls, value):
        if value is not None and public_web_url(value) is None:
            raise ValueError("Public HTTP(S) destination required")
        return value

    @model_validator(mode="after")
    def resolved(self):
        if self.status == "resolved" and not self.destination_url and not self.contact_text:
            raise ValueError("Missing destination")
        return self
