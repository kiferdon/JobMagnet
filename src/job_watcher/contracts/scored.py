"""Explicit V3 score evidence; old V2 payloads remain unchanged."""

from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator

from .base import WireModel
from .live import EvaluationV2, MatchResultV2, decimal_value


class CriterionScore(WireModel):
    field: str
    kind: Literal["required", "preference"]
    outcome: Literal["matched", "mismatched", "unknown", "exempt"]
    weight: Decimal
    match: Decimal = Field(ge=0, le=1)

    @field_validator("weight", "match", mode="before")
    @classmethod
    def numeric(cls, value):
        return decimal_value(value)


class ScoredMatchResult(MatchResultV2):
    evaluator_version: Literal["rules-v3"] = "rules-v3"
    score: Decimal = Field(ge=0, le=1)
    coverage: Decimal = Field(ge=0, le=1)
    score_state: Literal["scored", "insufficient"]
    breakdown: list[CriterionScore]

    @field_validator("score", "coverage", mode="before")
    @classmethod
    def numeric(cls, value):
        return decimal_value(value)


class EvaluationV3(EvaluationV2):
    profile_results: list[ScoredMatchResult]
