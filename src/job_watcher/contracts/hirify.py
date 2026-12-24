"""Internal versioned work item derived from a verified Hirify webhook."""

from datetime import datetime
import re

from pydantic import Field, field_validator

from .base import WireModel, utc_timestamp


class HirifyWebhookJob(WireModel):
    slug: str = Field(min_length=1, max_length=255)
    feed_ids: list[int] = Field(min_length=1, max_length=100)
    is_reopen: bool
    delivered_at: datetime

    @field_validator("slug")
    @classmethod
    def safe_slug(cls, value):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError("invalid vacancy slug")
        return value

    @field_validator("feed_ids")
    @classmethod
    def positive_ids(cls, value):
        if any(i <= 0 for i in value):
            raise ValueError("invalid feed IDs")
        return sorted(set(value))

    @field_validator("delivered_at")
    @classmethod
    def time(cls, value):
        return utc_timestamp(value)
