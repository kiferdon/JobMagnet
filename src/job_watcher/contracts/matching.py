"""Profile rules and the snapshots passed to the notification service."""

from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from .base import WireModel
from .publications import Compensation, Facts


class Criterion(WireModel):
    field: Literal["skills", "work_arrangement", "hiring_countries", "compensation"]
    operator: Literal["all_of", "equals", "intersects", "at_least"]
    operand: Any

    @model_validator(mode="after")
    def validate_predicate(self):
        operators = {
            "skills": "all_of",
            "work_arrangement": "equals",
            "hiring_countries": "intersects",
            "compensation": "at_least",
        }
        if self.operator != operators[self.field]:
            raise ValueError("unsupported field/operator combination")
        if self.field in {"skills", "hiring_countries"}:
            if (
                not isinstance(self.operand, list)
                or not self.operand
                or any(not isinstance(item, str) or not item.strip() for item in self.operand)
            ):
                raise ValueError("set criterion requires a nonempty list of strings")
        elif self.field == "work_arrangement":
            if self.operand not in ("remote", "hybrid", "on_site"):
                raise ValueError("unsupported work arrangement")
        else:
            compensation = Compensation.model_validate(self.operand)
            object.__setattr__(self, "operand", compensation)
        return self


class Profile(WireModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    version: int = Field(gt=0)
    enabled: bool = True
    required: list[Criterion] = Field(min_length=1)
    stop_factors: list[Criterion] = Field(default_factory=list)
    preferences: list[Criterion] = Field(default_factory=list)
    unknown_policy: Literal["potential", "reject"] = "potential"
    cv_references: list[str] = Field(default_factory=list)


class MatchResult(WireModel):
    profile_id: str
    profile_name: str
    profile_version: int = Field(gt=0)
    evaluator_version: Literal["rules-v1"] = "rules-v1"
    category: Literal["strong", "potential", "rejected"]
    satisfied: list[str]
    violated: list[str]
    unknown: list[str]
    preference_observations: list[str] = Field(default_factory=list)


class EvaluationPayload(WireModel):
    vacancy_id: UUID
    vacancy_version: int = Field(gt=0)
    facts: Facts
    application_url: str | None
    provenance: dict[str, list[str]]
    profile_results: list[MatchResult]
