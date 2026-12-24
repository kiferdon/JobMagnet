"""Weekly system health report: the bot requests it, the matcher computes it.

The bot owns the schedule and the delivered snapshot; the matcher computes the
figures from its own schema only and answers with aggregate counts. Labels are
error codes, source IDs and host names, never vacancy text.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from .base import WireModel, utc_timestamp

REQUESTED_ROUTE = "health.report.requested"
COMPUTED_ROUTE = "health.report.computed"
MAX_BREAKDOWN = 8
LABEL_PATTERN = r"^[\w.@:/+ -]{1,120}$"


class HealthCount(WireModel):
    key: str = Field(pattern=LABEL_PATTERN)
    count: int = Field(ge=0)


Breakdown = list[HealthCount]


def _breakdown(value):
    if len(value) > MAX_BREAKDOWN:
        raise ValueError("breakdown exceeds the item limit")
    if len({item.key for item in value}) != len(value):
        raise ValueError("duplicate breakdown key")
    return value


class ContentOutcomes(WireModel):
    """Current content outcome of the vacancies first seen in a window."""

    full: int = Field(default=0, ge=0)
    telegram_post: int = Field(default=0, ge=0)
    post_fallback: int = Field(default=0, ge=0)
    short: int = Field(default=0, ge=0)
    unavailable: int = Field(default=0, ge=0)
    pending: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    filtered: int = Field(default=0, ge=0)
    no_job: int = Field(default=0, ge=0)


class RetrievalStats(WireModel):
    """Description requests last (re)requested in a window, by current state."""

    requests: int = Field(default=0, ge=0)
    succeeded: int = Field(default=0, ge=0)
    listings: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    superseded: int = Field(default=0, ge=0)
    in_flight: int = Field(default=0, ge=0)


class CodexStats(WireModel):
    batches: int = Field(default=0, ge=0)
    failed_batches: int = Field(default=0, ge=0)
    items: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    unknown_usage_batches: int = Field(default=0, ge=0)


class HealthWindow(WireModel):
    start: datetime
    end: datetime
    posts_received: int = Field(default=0, ge=0)
    new_vacancies: int = Field(default=0, ge=0)
    assessed_vacancies: int = Field(default=0, ge=0)
    content: ContentOutcomes = Field(default_factory=ContentOutcomes)
    unavailable_reasons: Breakdown = Field(default_factory=list)
    unavailable_sources: Breakdown = Field(default_factory=list)
    unavailable_domains: Breakdown = Field(default_factory=list)
    retrieval: RetrievalStats = Field(default_factory=RetrievalStats)
    retrieval_failures: Breakdown = Field(default_factory=list)
    retrieval_failing_domains: Breakdown = Field(default_factory=list)
    codex: CodexStats = Field(default_factory=CodexStats)
    codex_batch_errors: Breakdown = Field(default_factory=list)
    codex_job_failures: Breakdown = Field(default_factory=list)

    @field_validator("start", "end")
    @classmethod
    def aware(cls, value):
        return utc_timestamp(value)

    @field_validator(
        "unavailable_reasons",
        "unavailable_sources",
        "unavailable_domains",
        "retrieval_failures",
        "retrieval_failing_domains",
        "codex_batch_errors",
        "codex_job_failures",
    )
    @classmethod
    def bounded(cls, value):
        return _breakdown(value)

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.end:
            raise ValueError("health window must end after it starts")
        return self


class HealthBacklog(WireModel):
    """Matcher work that is outstanding when the report is computed."""

    retrieval_pending: int = Field(default=0, ge=0)
    retrieval_retrying: int = Field(default=0, ge=0)
    retrieval_stuck: int = Field(default=0, ge=0)
    codex_pending: int = Field(default=0, ge=0)
    codex_processing: int = Field(default=0, ge=0)
    codex_waiting_content: int = Field(default=0, ge=0)
    codex_oldest_pending_at: datetime | None = None
    codex_paused_until: datetime | None = None
    codex_last_error_code: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,80}$")

    @field_validator("codex_oldest_pending_at", "codex_paused_until")
    @classmethod
    def aware(cls, value):
        return None if value is None else utc_timestamp(value)


class HealthReportRequested(WireModel):
    request_id: UUID
    owner_id: str = Field(min_length=1, max_length=100)
    trigger: Literal["scheduled", "manual"]
    window_end: datetime
    window_days: int = Field(default=7, ge=1, le=31)
    requested_at: datetime

    @field_validator("window_end", "requested_at")
    @classmethod
    def aware(cls, value):
        return utc_timestamp(value)


class HealthReportComputed(WireModel):
    request_id: UUID
    owner_id: str = Field(min_length=1, max_length=100)
    computed_at: datetime
    current: HealthWindow
    previous: HealthWindow
    backlog: HealthBacklog

    @field_validator("computed_at")
    @classmethod
    def aware(cls, value):
        return utc_timestamp(value)

    @model_validator(mode="after")
    def adjacent(self):
        if self.previous.end != self.current.start:
            raise ValueError("the previous window must end where the current one starts")
        return self


class HealthWindowDetails(WireModel):
    source_mix: Breakdown = Field(default_factory=list, max_length=MAX_BREAKDOWN)
    vacancies_from_other_sources: int = Field(default=0, ge=0)
    retrieval_cooldown_timeouts: int = Field(default=0, ge=0)
    codex_failed_jobs: int = Field(default=0, ge=0)
    codex_latency_samples: int = Field(default=0, ge=0)
    codex_p50_queue_seconds: int | None = Field(default=None, ge=0)
    codex_p95_job_seconds: int | None = Field(default=None, ge=0)


class HealthReportComputedV2(HealthReportComputed):
    current_details: HealthWindowDetails
    previous_details: HealthWindowDetails
    comparable_content_mix: bool
    oldest_retrieval_pending_at: datetime | None = None
    oldest_codex_waiting_at: datetime | None = None

    @field_validator("oldest_retrieval_pending_at", "oldest_codex_waiting_at")
    @classmethod
    def backlog_timestamp(cls, value):
        return None if value is None else utc_timestamp(value)
