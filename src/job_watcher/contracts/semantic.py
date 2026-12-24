"""Versioned API-origin input and semantic output; prior wire contracts stay intact."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .base import WireModel, utc_timestamp
from .live import EvaluationV2
from .scored import ScoredMatchResult
from .feedback_learning import FeedbackEffect
from .preview import VacancyPreview


class CodexSettings(WireModel):
    enabled: bool = False
    batch_size: int = Field(default=5, ge=1, le=5)
    flush_seconds: int = Field(default=600, ge=0, le=900)
    model: str = Field(default="gpt-6.2-sol", min_length=1, max_length=100)
    reasoning: Literal["low", "medium", "high"] = "low"
    timeout_seconds: int = Field(default=120, ge=1, le=240)
    lease_seconds: int = Field(default=300, ge=60, le=600)
    max_attempts: int = Field(default=5, ge=1, le=10)
    daily_batch_limit: int | None = Field(default=50, ge=1, le=1000)
    daily_token_budget: int | None = Field(default=100000, ge=1000)
    max_input_characters: int = Field(default=50000, ge=1000, le=150000)
    max_single_input_characters: int | None = Field(default=None, ge=1000, le=150000)

    def matching_input_limit(self, item_count: int) -> int:
        if item_count == 1 and self.max_single_input_characters is not None:
            return self.max_single_input_characters
        return self.max_input_characters

    @model_validator(mode="after")
    def timing(self):
        if self.matching_input_limit(1) < self.max_input_characters:
            raise ValueError("the singleton input limit must cover the batch input limit")
        if self.lease_seconds <= self.timeout_seconds + 30:
            raise ValueError("Codex lease must cover request timeout and settlement")
        if self.flush_seconds + self.timeout_seconds > 900:
            raise ValueError("Codex flush plus inference must fit fifteen minutes")
        return self


class JevSettings(WireModel):
    """Jev pre-filter beside Codex: ``shadow`` only records decisions; ``filter`` applies
    the strict decision before Codex, failing open when Jev has not decided in time."""

    enabled: bool = False
    mode: Literal["shadow", "filter"] = "shadow"
    filter_wait_minutes: int = Field(default=30, ge=1, le=1440)
    model: str = Field(default="jev-1.14.0", min_length=1, max_length=100)
    cutoff: Decimal = Field(default=Decimal("0.35"), ge=0, le=1)
    batch_size: int = Field(default=5, ge=1, le=20)
    timeout_seconds: int = Field(default=60, ge=5, le=240)
    lease_seconds: int = Field(default=900, ge=60, le=3600)
    max_attempts: int = Field(default=3, ge=1, le=10)
    daily_vacancy_limit: int = Field(default=500, ge=1, le=5000)
    lookback_hours: int = Field(default=24, ge=1, le=168)

    @model_validator(mode="after")
    def timing(self):
        # Two requests per vacancy, each with its own timeout and up to 4 retries.
        if self.lease_seconds < self.batch_size * 2 * self.timeout_seconds:
            raise ValueError("Jev lease must cover every request in a batch")
        return self


class ApiVacancyContent(WireModel):
    origin: Literal["hirify_api"] = "hirify_api"
    application_url: str
    text: str = Field(min_length=1, max_length=150000, repr=False)
    fetched_at: datetime
    notify: bool = False

    @field_validator("application_url")
    @classmethod
    def job_url(cls, value):
        from job_watcher.web_reader.hirify_normalization import hirify_job_id

        if hirify_job_id(value) is None:
            raise ValueError("API content needs a canonical Hirify job link")
        return value

    @field_validator("fetched_at")
    @classmethod
    def time(cls, value):
        return utc_timestamp(value)


class ApiVacancyContentV2(ApiVacancyContent):
    original_url: str | None = None
    content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("original_url")
    @classmethod
    def public_original(cls, value):
        from .company import public_web_url

        if value is not None and public_web_url(value) is None:
            raise ValueError("original vacancy URL must be public HTTP(S)")
        return value

    @model_validator(mode="after")
    def exact_content_hash(self):
        from hashlib import sha256

        digest = sha256(self.text.encode()).hexdigest()
        if self.content_sha256 is not None and self.content_sha256 != digest:
            raise ValueError("API content hash mismatch")
        object.__setattr__(self, "content_sha256", digest)
        return self


class SemanticMatchResult(ScoredMatchResult):
    evaluator_version: Literal[
        "codex-batch-v1", "codex-batch-v2", "codex-batch-v3", "codex-batch-v4"
    ] = "codex-batch-v2"
    explanation: str = Field(min_length=1, max_length=600)
    evidence: list[str] = Field(max_length=30)
    model: str
    feedback_applied: list[str] = Field(default_factory=list, max_length=100)
    eligibility: Literal["passed", "unknown", "failed"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    candidate_fact_ids: list[str] = Field(
        default_factory=list, max_length=200, exclude_if=lambda v: not v
    )
    cv_references: list[str] = Field(
        default_factory=list, max_length=20, exclude_if=lambda v: not v
    )


class EvaluationV4(EvaluationV2):
    profile_results: list[SemanticMatchResult]


class EvaluationV5(EvaluationV4):
    """Explicit eligibility alongside substantive professional scores."""


class EvaluationV6(EvaluationV5):
    preference_revisions: dict[str, int] = Field(default_factory=dict)


class ContentAwareMatchResult(SemanticMatchResult):
    content_quality: Literal["complete", "post_fallback", "fragment"]


class EvaluationV7(EvaluationV6):
    content_origin: Literal["telegram_post", "original_page"]
    profile_results: list[ContentAwareMatchResult]


class EvaluationV8(EvaluationV7):
    """Pinned display excerpts; raw publication facts keep their original evidence."""

    content_origin: Literal["hirify_api", "telegram_post", "original_page"]
    preview: VacancyPreview | None = None


class CriterionJudgment(WireModel):
    id: str
    outcome: Literal["matched", "mismatched", "unknown", "exempt"]
    evidence: str = Field(max_length=300)


class SemanticConcern(WireModel):
    kind: Literal["blocker", "unknown"]
    reason: str = Field(min_length=1, max_length=300)
    evidence: str = Field(max_length=300)
    criterion_ids: list[str] = Field(default_factory=list, max_length=100)
    feedback_rule_ids: list[str] = Field(default_factory=list, max_length=100)


class ProfileJudgment(WireModel):
    profile_id: str
    score: str = Field(pattern=r"^(?:0(?:\.\d{1,2})?|1(?:\.0{1,2})?)$")
    explanation: str = Field(min_length=1, max_length=600)
    criteria: list[CriterionJudgment] = Field(max_length=100)
    category: Literal["strong", "potential", "rejected"]
    concerns: list[SemanticConcern] = Field(max_length=5)
    feedback_effects: list[FeedbackEffect] = Field(default_factory=list, max_length=100)
    candidate_fact_ids: list[str] = Field(default_factory=list, max_length=200)

    @property
    def decimal_score(self) -> Decimal:
        return Decimal(self.score)
