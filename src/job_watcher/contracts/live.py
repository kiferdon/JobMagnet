"""Version-two raw publications, evidence, and independently evaluated profiles."""

from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from .base import WireModel, utc_timestamp
from .matching import MatchResult
from .publications import Compensation, PublicationInput
from .search_policy import WorkOptionsPolicy, CandidateSnapshot


def decimal_value(value):
    if not isinstance(value, (str, Decimal)):
        raise ValueError("decimal values must be strings")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid decimal value") from None
    if not result.is_finite() or result < 0:
        raise ValueError("decimal value must be finite and nonnegative")
    return result


class CompensationRange(WireModel):
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    currency: str
    period: Literal["hour", "month", "year"]
    basis: Literal["gross", "net"] | None = None

    @field_validator("minimum", "maximum", mode="before")
    @classmethod
    def amount(cls, value):
        return decimal_value(value) if value is not None else None

    @field_validator("currency")
    @classmethod
    def currency_code(cls, value):
        return Compensation.valid_currency(value)

    @model_validator(mode="after")
    def bounds(self):
        if self.minimum is None and self.maximum is None:
            raise ValueError("at least one compensation bound is required")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("compensation bounds are reversed")
        return self


class FactEvidence(WireModel):
    source_id: str
    external_id: str
    start: int = Field(ge=0)
    end: int = Field(gt=0)

    @model_validator(mode="after")
    def ordered_span(self):
        if self.end <= self.start:
            raise ValueError("evidence span must be nonempty")
        return self


class FactsV2(WireModel):
    role: str | None = None
    company: str | None = None
    company_website_url: str | None = None
    company_careers_url: str | None = None
    hiring_locations: list[str] | None = None
    seniority: str | None = None
    experience_years_min: Decimal | None = None
    skills: list[str] | None = None
    work_arrangement: Literal["remote", "hybrid", "on_site"] | None = None
    hiring_countries: list[str] | None = None
    work_authorization: list[str] | None = None
    required_overlap_hours: Decimal | None = None
    working_languages: list[str] | None = None
    employment_types: list[str] | None = None
    exclusions: list[str] | None = None
    compensation: CompensationRange | None = None
    evidence: dict[str, list[FactEvidence]] = Field(default_factory=dict)
    extractor_version: str = "templates-v1"

    @field_validator("company_website_url", "company_careers_url")
    @classmethod
    def company_link(cls, value):
        from .company import public_web_url

        if value is not None and public_web_url(value) is None:
            raise ValueError("invalid company link")
        return value

    @field_validator("experience_years_min", "required_overlap_hours", mode="before")
    @classmethod
    def numeric_fact(cls, value):
        return decimal_value(value) if value is not None else None

    @field_validator(
        "skills",
        "hiring_countries",
        "hiring_locations",
        "work_authorization",
        "working_languages",
        "employment_types",
        "exclusions",
    )
    @classmethod
    def nonempty_members(cls, value):
        if value is not None and any(not item.strip() for item in value):
            raise ValueError("fact members must be nonempty")
        return value


FIELD_OPERATORS = {
    "work_options": "any_of",
    "role": "one_of",
    "seniority": "one_of",
    "skills": "all_of",
    "work_arrangement": "one_of",
    "hiring_countries": "intersects",
    "work_authorization": "subset_of",
    "work_eligibility": "eligible_for",
    "experience_years_min": "at_most",
    "required_overlap_hours": "at_most",
    "working_languages": "subset_of",
    "employment_types": "intersects",
    "exclusions": "contains_any",
    "compensation": "at_least",
}


class WorkEligibility(WireModel):
    contractor_countries: list[str] = Field(default_factory=list)
    assumed_authorization_countries: list[str] = Field(default_factory=list)
    held_authorizations: list[str] = Field(default_factory=list)

    @field_validator("contractor_countries", "assumed_authorization_countries")
    @classmethod
    def country_codes(cls, value):
        import re

        if any(
            not re.fullmatch(r"[A-Z]{2}", code) or code in {"EU", "ZZ", "UK", "WW"}
            for code in value
        ):
            raise ValueError("eligibility jurisdictions require country codes")
        if len(set(value)) != len(value):
            raise ValueError("duplicate eligibility country")
        return value

    @model_validator(mode="after")
    def usable(self):
        if not (
            self.contractor_countries
            or self.assumed_authorization_countries
            or self.held_authorizations
        ):
            raise ValueError("at least one eligibility policy is required")
        if any(not label.strip() for label in self.held_authorizations):
            raise ValueError("authorization labels must be nonempty")
        return self


class LiveCriterion(WireModel):
    field: str
    operator: str
    operand: Any
    weight: Decimal = Field(default=Decimal("1"), exclude_if=lambda value: value == 1)
    when_unknown: Literal["potential", "reject", "allow_absent"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("weight", mode="before")
    @classmethod
    def valid_weight(cls, value):
        return decimal_value(value)

    @model_validator(mode="after")
    def valid_predicate(self):
        if FIELD_OPERATORS.get(self.field) != self.operator:
            raise ValueError("unsupported live field/operator")
        value = self.operand
        if self.when_unknown == "allow_absent" and self.field != "compensation":
            raise ValueError("allow_absent applies only to compensation")
        if self.field == "work_options":
            value = WorkOptionsPolicy.model_validate(value)
        elif self.field == "work_eligibility":
            value = WorkEligibility.model_validate(value)
        elif self.field == "compensation":
            value = Compensation.model_validate(value)
        elif self.operator == "at_most":
            value = decimal_value(value)
        elif (
            not isinstance(value, list)
            or not value
            or any(not isinstance(item, str) or not item.strip() for item in value)
        ):
            raise ValueError("criterion requires a nonempty string set")
        if self.field == "work_arrangement" and not set(value) <= {"remote", "hybrid", "on_site"}:
            raise ValueError("invalid work arrangement")
        object.__setattr__(self, "operand", value)
        return self


class LiveProfile(WireModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    version: int = Field(gt=0)
    enabled: bool = True
    required: list[LiveCriterion] = Field(min_length=1)
    stop_factors: list[LiveCriterion] = Field(default_factory=list)
    preferences: list[LiveCriterion] = Field(default_factory=list)
    unknown_policy: Literal["potential", "reject"] = "potential"
    cv_references: list[str] = Field(default_factory=list)
    declared_fields: list[str] = Field(default_factory=list)
    informational_fields: list[str] = Field(default_factory=list)
    reviewed: bool = False
    professional_focus: str | None = Field(
        default=None, min_length=1, max_length=2000, exclude_if=lambda v: v is None
    )
    policy_version: int | None = Field(default=None, gt=0, exclude_if=lambda v: v is None)
    candidate: CandidateSnapshot | None = Field(
        default=None, repr=False, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def usable_score_weights(self):
        if not any(rule.weight > 0 for rule in self.required + self.preferences):
            raise ValueError("at least one scoring criterion must have positive weight")
        return self


class MatchResultV2(MatchResult):
    evaluator_version: Literal["rules-v2"] = "rules-v2"


class PublicationV2(WireModel):
    source_id: str = Field(min_length=1, max_length=200)
    source_type: Literal["telegram", "web"] = "telegram"
    external_id: str = Field(min_length=1, max_length=500)
    source_revision: int = Field(gt=0)
    candidate_urls: list[str] = Field(default_factory=list)
    publication_url: str | None = None
    application_url: str | None = None
    text: str = Field(max_length=500000, repr=False)
    published_at: datetime | None = None
    source_edited_at: datetime | None = None
    discovered_at: datetime
    ats_namespace: str | None = None
    employer_job_id: str | None = None
    content_hash: str | None = None

    @field_validator("published_at", "source_edited_at", "discovered_at")
    @classmethod
    def time(cls, value):
        return utc_timestamp(value) if value is not None else None

    @field_validator("publication_url", "application_url")
    @classmethod
    def url(cls, value):
        return PublicationInput.safe_source_url(value)

    @field_validator("candidate_urls")
    @classmethod
    def candidates(cls, value):
        return [PublicationInput.safe_source_url(url) for url in value]

    @model_validator(mode="after")
    def identity(self):
        if bool(self.ats_namespace) != bool(self.employer_job_id):
            raise ValueError("ATS identity requires both components")
        raw = {
            "text": self.text,
            "candidate_urls": self.candidate_urls,
            "publication_url": self.publication_url,
            "application_url": self.application_url,
            "ats_namespace": self.ats_namespace,
            "employer_job_id": self.employer_job_id,
        }
        digest = sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if self.content_hash is not None and self.content_hash != digest:
            raise ValueError("content hash mismatch")
        object.__setattr__(self, "content_hash", digest)
        return self


class EvaluationV2(WireModel):
    vacancy_id: UUID
    vacancy_version: int = Field(gt=0)
    facts: FactsV2
    application_url: str | None = None
    publication_urls: list[str] = Field(default_factory=list)
    published_at: datetime | None = None
    discovered_at: datetime
    evaluated_at: datetime
    profile_results: list[MatchResultV2]
    provenance: dict[str, list[str]] = Field(default_factory=dict)
    notify: bool = True

    @field_validator("published_at", "discovered_at", "evaluated_at")
    @classmethod
    def time(cls, value):
        return utc_timestamp(value) if value is not None else None

    @field_validator("application_url")
    @classmethod
    def url(cls, value):
        return PublicationInput.safe_source_url(value)

    @field_validator("publication_urls")
    @classmethod
    def urls(cls, value):
        return [PublicationInput.safe_source_url(item) for item in value]
