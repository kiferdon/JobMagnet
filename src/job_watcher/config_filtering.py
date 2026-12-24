"""Small, bounded administrative templates; uncertain content always passes."""

import re

from pydantic import Field, PrivateAttr, model_validator

from .contracts.base import WireModel


class AdministrativeTemplate(WireModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    pattern: str = Field(min_length=1, max_length=256)
    source_ids: list[str] = Field(default_factory=list, max_length=50)
    active: bool = False
    reviewed: bool = False
    _compiled: re.Pattern = PrivateAttr()

    @model_validator(mode="after")
    def validate_template(self):
        # No repetition, grouping, backreferences or lookaround: bounded matching
        # time without handing configurable Python regex arbitrary computation.
        plain = re.sub(r"\\[\\.+*?{}()\[\]^$|sntdr-]", "", self.pattern)
        if re.search(r"[\\*+?{}()]", plain) or self.pattern.count("|") > 8:
            raise ValueError("administrative regex cannot contain repetition or grouping")
        try:
            compiled = re.compile(self.pattern, re.IGNORECASE)
        except re.error:
            raise ValueError("invalid administrative template") from None
        if compiled.fullmatch("") or (self.active and not self.reviewed):
            raise ValueError("active templates require review and cannot match empty input")
        if any(not value or len(value) > 200 for value in self.source_ids):
            raise ValueError("invalid administrative source ID")
        self._compiled = compiled
        return self


class AdmissionSettings(WireModel):
    enabled: bool = True
    max_template_characters: int = Field(default=2000, ge=100, le=4000)
    templates: list[AdministrativeTemplate] = Field(default_factory=list, max_length=50)
    # Vacancy-level gates for automatic evaluation and delivery. Owner-initiated
    # reprocessing and on-demand reads still reach these vacancies.
    # Age is measured from the newest source post; null disables the limit.
    max_vacancy_age_days: int | None = Field(default=21, ge=1, le=365)
    # Skip vacancies whose every job link was confirmed removed or archived.
    exclude_unavailable: bool = True

    @model_validator(mode="after")
    def unique_templates(self):
        if len({t.id for t in self.templates}) != len(self.templates):
            raise ValueError("duplicate administrative template ID")
        return self
