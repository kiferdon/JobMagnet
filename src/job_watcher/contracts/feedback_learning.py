"""A reversible interpretation of the owner's own feedback, never vacancy instructions."""

from datetime import datetime
from typing import Literal
from uuid import UUID
from pydantic import Field, field_validator, model_validator
from .base import WireModel, utc_timestamp


class LearnedFeedbackRule(WireModel):
    mode: Literal["hard", "soft"]
    condition: str = Field(min_length=1, max_length=800)
    profile_ids: list[str] = Field(min_length=1, max_length=100)


class FeedbackInterpretation(WireModel):
    status: Literal["learned", "clarification", "ignored"]
    rules: list[LearnedFeedbackRule] = Field(max_length=8)
    question: str | None = Field(max_length=700)

    @model_validator(mode="after")
    def consistent(self):
        if (self.status == "learned") != bool(self.rules):
            raise ValueError("Learned feedback requires rules")
        if self.status == "clarification":
            if not self.question or not self.question.strip():
                raise ValueError("Clarification requires a question")
        elif self.question is not None:
            raise ValueError("Only clarification may contain a question")
        return self


class FeedbackInterpreted(FeedbackInterpretation):
    status: Literal["learned", "clarification", "ignored", "needs_capacity"]
    message: str | None = Field(default=None, max_length=700)
    error_code: str | None = Field(default=None, max_length=100)
    feedback_id: UUID
    owner_id: str = Field(min_length=1, max_length=100)
    revision: int = Field(gt=0)
    recorded_at: datetime

    @field_validator("recorded_at")
    @classmethod
    def aware(cls, value):
        return utc_timestamp(value)


class FeedbackEffect(WireModel):
    rule_id: str = Field(min_length=1, max_length=100)
    outcome: Literal["excluded", "preferred", "penalized", "not_applicable", "unknown"]
    evidence: str = Field(max_length=300)
