"""Publication inputs and the facts supplied by synthetic source adapters."""

import hashlib
import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_serializer, field_validator, model_validator

from .base import WireModel, utc_timestamp


class Compensation(WireModel):
    amount: Decimal
    currency: str = Field(min_length=3, max_length=3)
    period: Literal["hour", "month", "year"]
    basis: Literal["gross", "net"]
    # Owner-set minimums in other currencies, same period and basis. Pay is only
    # compared within one currency; nothing is converted.
    equivalents: dict[str, Decimal] = Field(
        default_factory=dict, max_length=20, exclude_if=lambda value: not value
    )

    @field_validator("amount", mode="before")
    @classmethod
    def valid_amount(cls, value):
        if not isinstance(value, (str, Decimal)):
            raise ValueError("amount must be a decimal string")
        try:
            amount = Decimal(value)
        except InvalidOperation:
            raise ValueError("amount must be a decimal string") from None
        if not amount.is_finite() or amount < 0:
            raise ValueError("amount must be finite and nonnegative")
        return amount

    @field_validator("currency")
    @classmethod
    def valid_currency(cls, value):
        if not value.isascii() or not value.isalpha() or value != value.upper():
            raise ValueError("currency must be a three-letter uppercase code")
        return value

    @field_serializer("amount")
    def serialize_amount(self, value):
        return str(value)

    @field_validator("equivalents", mode="before")
    @classmethod
    def valid_equivalents(cls, value):
        if not isinstance(value, dict):
            raise ValueError("equivalents must map currencies to amounts")
        return {
            cls.valid_currency(currency): cls.valid_amount(amount)
            for currency, amount in value.items()
        }

    @model_validator(mode="after")
    def distinct_equivalents(self):
        if self.currency in self.equivalents:
            raise ValueError("an equivalent repeats the main currency")
        return self

    @field_serializer("equivalents")
    def serialize_equivalents(self, value):
        return {currency: str(amount) for currency, amount in value.items()}

    def minimum_in(self, currency):
        """The owner's minimum in this currency, or None when it is not comparable."""
        return self.amount if currency == self.currency else self.equivalents.get(currency)


class Facts(WireModel):
    role: str | None = None
    company: str | None = None
    skills: list[str] | None = None
    work_arrangement: Literal["remote", "hybrid", "on_site"] | None = None
    hiring_countries: list[str] | None = None
    compensation: Compensation | None = None

    @field_validator("skills", "hiring_countries")
    @classmethod
    def valid_fact_sets(cls, value):
        if value is not None and any(not item.strip() for item in value):
            raise ValueError("fact set members must be nonempty")
        return value


class PublicationInput(WireModel):
    source_id: str = Field(min_length=1, max_length=200)
    external_id: str = Field(min_length=1, max_length=500)
    source_revision: int = Field(gt=0)
    source_url: str | None = None
    text: str = Field(max_length=500_000)
    facts: Facts
    published_at: datetime | None = None
    discovered_at: datetime
    ats_namespace: str | None = None
    employer_job_id: str | None = None
    content_hash: str | None = None

    @field_validator("published_at", "discovered_at")
    @classmethod
    def aware_time(cls, value):
        return utc_timestamp(value) if value is not None else None

    @field_validator("source_url")
    @classmethod
    def safe_source_url(cls, value):
        if value is None:
            return value
        try:
            parts = urlsplit(value)
            valid = (
                parts.scheme in {"http", "https"}
                and parts.hostname
                and not parts.username
                and not parts.password
                and not any(character.isspace() for character in value)
            )
            parts.port
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("source_url must be an HTTP(S) URL without credentials")
        return value

    @model_validator(mode="after")
    def valid_identity_and_hash(self):
        if bool(self.ats_namespace) != bool(self.employer_job_id):
            raise ValueError("ATS namespace and job ID must be provided together")
        if self.content_hash is not None and self.content_hash != content_hash(self):
            raise ValueError("content_hash does not match publication content")
        return self


class PublicationPayload(PublicationInput):
    source_type: Literal["telegram", "web"]
    content_hash: str


def content_hash(publication: PublicationInput) -> str:
    content = {
        "text": publication.text,
        "source_url": publication.source_url,
        "facts": publication.facts.model_dump(mode="json"),
    }
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
