"""Owner search settings: profile activity and weights, and acceptable work locations.

The bot owns these settings and publishes a full snapshot to the matcher. Weights
and activity only rank existing scores; the location setting narrows the shared
work_options criterion for vacancies evaluated after it changes. Nothing here
requests a rescore.
"""

from datetime import datetime
from decimal import Decimal
import re

from pydantic import Field, field_validator, model_validator

from .base import WireModel, utc_timestamp

WEIGHT_STEP = Decimal("0.1")
_PROFILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
COUNTRY_NAMES = {
    "AE": "UAE",
    "AM": "Armenia",
    "CY": "Cyprus",
    "GE": "Georgia",
    "KZ": "Kazakhstan",
    "RS": "Serbia",
    "RU": "Russia",
}


def country_name(code):
    return COUNTRY_NAMES.get(code, code)


class ProfileSetting(WireModel):
    active: bool = True
    weight: Decimal = Field(default=Decimal("1"), ge=0, le=1)

    @field_validator("weight", mode="before")
    @classmethod
    def decimal_weight(cls, value):
        if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
            raise ValueError("weight must be a decimal string")
        value = Decimal(str(value))
        if not value.is_finite() or value != value.quantize(Decimal("0.01")):
            raise ValueError("weight allows two decimal places")
        return value


class LocationSetting(WireModel):
    """remote_only accepts only remote routes; otherwise on-site, hybrid and
    relocation routes are acceptable in onsite_countries (None means every country
    the shared work policy allows) and, with employer relocation, elsewhere."""

    remote_only: bool = False
    onsite_countries: list[str] | None = Field(default=None, max_length=250)
    employer_relocation: bool = True

    @field_validator("onsite_countries")
    @classmethod
    def country_codes(cls, value):
        if value is not None and (
            len(set(value)) != len(value)
            or any(not re.fullmatch(r"[A-Z]{2}", code) for code in value)
        ):
            raise ValueError("location requires unique country codes")
        return sorted(value) if value is not None else None


class SearchSettings(WireModel):
    profiles: dict[str, ProfileSetting] = Field(default_factory=dict, max_length=50)
    location: LocationSetting = Field(default_factory=LocationSetting)

    @field_validator("profiles")
    @classmethod
    def profile_ids(cls, value):
        if any(not _PROFILE_ID.fullmatch(key) for key in value):
            raise ValueError("invalid profile ID")
        return value

    def profile(self, profile_id):
        return self.profiles.get(profile_id) or ProfileSetting()

    def weights(self, profile_ids):
        """Weights for active profiles; an inactive profile is absent and ignored."""
        return {
            ident: self.profile(ident).weight for ident in profile_ids if self.profile(ident).active
        }


class OwnerSearchSettingsChanged(WireModel):
    owner_id: str = Field(min_length=1, max_length=100)
    revision: int = Field(gt=0)
    settings: SearchSettings
    occurred_at: datetime

    @field_validator("occurred_at")
    @classmethod
    def utc(cls, value):
        return utc_timestamp(value)

    @model_validator(mode="after")
    def bounded(self):
        if len(self.model_dump_json()) > 20000:
            raise ValueError("search settings snapshot is too large")
        return self


def location_narrowing(location, allowed_countries):
    """work_options fields this location setting adds to the shared work policy, or
    None when the policy already expresses it (every allowed country, relocation)."""
    if location.remote_only:
        return {"remote_only": True}
    countries = [
        c
        for c in allowed_countries
        if location.onsite_countries is None or c in location.onsite_countries
    ]
    narrowing = {}
    if countries != list(allowed_countries):
        narrowing["onsite_countries"] = countries
    if not location.employer_relocation:
        narrowing["employer_relocation"] = False
    return narrowing or None
