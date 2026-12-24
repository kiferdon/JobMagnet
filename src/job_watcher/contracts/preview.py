"""Display-only excerpts pinned to one exact description, separate from raw facts."""

import re
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .base import WireModel
from .company import public_web_url


class PreviewText(WireModel):
    value: str = Field(min_length=1, max_length=300)
    start: int = Field(ge=0)
    end: int = Field(gt=0)

    @model_validator(mode="after")
    def exact_span_length(self):
        if self.end - self.start != len(self.value):
            raise ValueError("preview text must preserve its source span")
        return self


class PreviewWorkOption(WireModel):
    value: Literal["remote", "hybrid", "on_site"]
    start: int = Field(ge=0)
    end: int = Field(gt=0)

    @model_validator(mode="after")
    def nonempty_span(self):
        if self.end <= self.start:
            raise ValueError("work option evidence must be nonempty")
        return self


class VacancyPreview(WireModel):
    content_key: str = Field(min_length=1, max_length=2048)
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    # v2: title/employer may be validated verbatim model quotes from the same text.
    extractor_version: Literal["job-card-v1", "job-card-v2"] = "job-card-v1"
    role: PreviewText | None = None
    company: PreviewText | None = None
    compensation: PreviewText | None = None
    work_arrangements: list[PreviewWorkOption] = Field(default_factory=list, max_length=3)

    @field_validator("content_key")
    @classmethod
    def content_reference(cls, value):
        if not re.fullmatch(r"telegram:[^:\s]+:\S+", value) and public_web_url(value) is None:
            raise ValueError("preview requires a public URL or an internal post reference")
        return value

    @model_validator(mode="after")
    def distinct_options(self):
        values = [option.value for option in self.work_arrangements]
        if len(values) != len(set(values)):
            raise ValueError("preview work options must be distinct")
        return self
