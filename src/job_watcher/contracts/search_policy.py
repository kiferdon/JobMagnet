"""Owner-declared work options and confirmed candidate evidence snapshots."""

from hashlib import sha256
import json
import re
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .base import WireModel


class WorkOptionsPolicy(WireModel):
    allowed_countries: list[str] = Field(min_length=1, max_length=250)
    easy_authorization_countries: list[str] = Field(default_factory=list, max_length=250)
    contractor_countries: list[str] = Field(default_factory=list, max_length=250)
    europe_includes: list[str] = Field(default_factory=list, max_length=250)
    excluded_remote_regions: list[Literal["EU", "EEA"]] = Field(default_factory=list, max_length=2)
    held_authorizations: list[str] = Field(default_factory=list, max_length=100)
    remote_without_geography: Literal["worldwide", "unknown"] = "unknown"
    employer_relocation: bool = True
    # Owner /location narrowing: on-site/hybrid geography (None: allowed_countries)
    # and remote-only. Omitted when unset so existing snapshots keep their identity.
    onsite_countries: list[str] | None = Field(
        default=None, max_length=250, exclude_if=lambda value: value is None
    )
    remote_only: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator(
        "allowed_countries",
        "easy_authorization_countries",
        "contractor_countries",
        "europe_includes",
    )
    @classmethod
    def jurisdictions(cls, value):
        if len(value) != len(set(value)) or any(
            not re.fullmatch(r"[A-Z]{2}", c) or c in {"EU", "WW", "UK", "ZZ"} for c in value
        ):
            raise ValueError("work policy requires unique country codes")
        return value

    @field_validator("held_authorizations")
    @classmethod
    def nonempty_authorizations(cls, value):
        if any(not label.strip() for label in value) or len(value) != len(set(value)):
            raise ValueError("authorization labels must be nonempty and unique")
        return value

    @field_validator("excluded_remote_regions")
    @classmethod
    def unique_regions(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("duplicate excluded remote region")
        return value

    @model_validator(mode="after")
    def applicable_assumptions(self):
        if not set(self.easy_authorization_countries) <= set(self.allowed_countries):
            raise ValueError("easy authorization countries must be allowed countries")
        if self.onsite_countries is not None and (
            len(self.onsite_countries) != len(set(self.onsite_countries))
            or not set(self.onsite_countries) <= set(self.allowed_countries)
        ):
            raise ValueError("on-site countries must be unique allowed countries")
        return self


class CandidateEvidence(WireModel):
    fact_id: str = Field(min_length=1, max_length=100)
    kind: str = Field(min_length=1, max_length=30)
    text: str = Field(min_length=1, max_length=12000, repr=False)
    language: Literal["en", "ru"]
    scope_id: str | None = None
    sources: list[str] = Field(min_length=1, max_length=20)


class CandidateSnapshot(WireModel):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    facts: list[CandidateEvidence] = Field(max_length=2000, repr=False)

    @model_validator(mode="after")
    def exact_snapshot(self):
        if len({f.fact_id for f in self.facts}) != len(self.facts):
            raise ValueError("duplicate candidate fact ID")
        data = [f.model_dump(mode="json") for f in self.facts]
        digest = sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if digest != self.sha256:
            raise ValueError("candidate snapshot hash mismatch")
        return self
