"""Owner-configurable numeric routing and digest scheduling."""

from decimal import Decimal
import re
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .contracts.base import WireModel


class MatchThresholds(WireModel):
    soft: Decimal = Field(default=Decimal("0.55"), ge=0, le=1)
    hard: Decimal = Field(default=Decimal("0.82"), ge=0, le=1)
    # Floor for scores provisionally assessed from a source post or fragment
    # because the full vacancy page was unavailable.
    partial: Decimal = Field(default=Decimal("0.40"), ge=0, le=1)

    @model_validator(mode="after")
    def ordered(self):
        if self.soft > self.hard:
            raise ValueError("soft match threshold must not exceed hard threshold")
        if self.partial > self.soft:
            if "partial" in self.model_fields_set:
                raise ValueError("partial-content threshold must not exceed soft threshold")
            # The default floor follows an owner-lowered soft threshold.
            object.__setattr__(self, "partial", self.soft)
        return self


class DigestSchedule(WireModel):
    enabled: bool = False
    version: int = Field(default=1, ge=1)
    weekdays: list[int] = Field(
        default_factory=lambda: list(range(1, 8)), min_length=1, max_length=7
    )
    time: str = "10:00"
    include_hard_matches: bool = True
    send_empty: bool = True
    max_entries: int = Field(default=100, ge=1, le=1000)
    missed_runs: Literal["coalesce", "next_scheduled"] = "coalesce"

    @field_validator("time")
    @classmethod
    def hhmm(cls, value):
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
            raise ValueError("digest time must use HH:MM")
        return value

    @field_validator("weekdays")
    @classmethod
    def valid_days(cls, value):
        if len(set(value)) != len(value) or any(
            type(day) is not int or not 1 <= day <= 7 for day in value
        ):
            raise ValueError("weekdays must be unique ISO weekdays 1–7")
        return value


class HealthReportSchedule(WireModel):
    """Planned system health reports (bot-owned); /health asks on demand."""

    enabled: bool = False
    weekdays: list[int] = Field(default_factory=lambda: [1], min_length=1, max_length=7)
    time: str = "10:00"
    missed_runs: Literal["coalesce", "next_scheduled"] = "coalesce"

    @field_validator("time")
    @classmethod
    def hhmm(cls, value):
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
            raise ValueError("health report time must use HH:MM")
        return value

    @field_validator("weekdays")
    @classmethod
    def valid_days(cls, value):
        if len(set(value)) != len(value) or any(
            type(day) is not int or not 1 <= day <= 7 for day in value
        ):
            raise ValueError("weekdays must be unique ISO weekdays 1–7")
        return value
