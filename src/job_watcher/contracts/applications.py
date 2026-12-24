"""Versioned application preparation data. Private content stays in writer storage."""

from datetime import datetime
from hashlib import sha256
import json
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from .base import WireModel, utc_timestamp
from .company import public_web_url
from .content import PublicationReference, validate_content_key


class ContentReference(WireModel):
    origin: Literal["hirify_api"] = "hirify_api"
    canonical_url: str = Field(max_length=2048)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("canonical_url")
    @classmethod
    def canonical_hirify_url(cls, value):
        from job_watcher.web_reader.hirify_normalization import hirify_job_id

        if hirify_job_id(value) is None:
            raise ValueError("content reference requires a Hirify vacancy URL")
        return value


def source_content_reference(text: str, canonical_url: str) -> ContentReference:
    return ContentReference(canonical_url=canonical_url, sha256=sha256(text.encode()).hexdigest())


class ApplicationContext(WireModel):
    vacancy_id: UUID
    vacancy_version: int = Field(gt=0)
    content: ContentReference
    fetched_at: datetime
    original_url: str | None = Field(default=None, max_length=2048)

    @field_validator("fetched_at")
    @classmethod
    def aware_time(cls, value):
        return utc_timestamp(value)

    @field_validator("original_url")
    @classmethod
    def external_web_url(cls, value):
        if value is not None and public_web_url(value) is None:
            raise ValueError("original vacancy URL must be public HTTP(S) without credentials")
        return value


class ContentReferenceV2(WireModel):
    origin: Literal["hirify_api", "telegram_post", "original_page"]
    canonical_url: str = Field(min_length=1, max_length=2048)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source: PublicationReference | None = None
    quality: Literal["complete", "post_fallback", "fragment"] = "complete"

    @model_validator(mode="after")
    def valid_origin(self):
        if self.origin == "hirify_api":
            ContentReference(canonical_url=self.canonical_url, sha256=self.sha256)
        else:
            validate_content_key(self.canonical_url, self.origin, self.source)
        return self


class ApplicationContextV2(ApplicationContext):
    content: ContentReferenceV2

    @model_validator(mode="after")
    def complete_description(self):
        if self.content.quality != "complete":
            raise ValueError("application preparation requires a complete description")
        return self


class JobIdentity(WireModel):
    owner_id: str = Field(min_length=1, max_length=100)
    session_id: UUID
    job_id: UUID
    revision: int = Field(ge=1)


class DraftRequest(JobIdentity):
    context: ApplicationContext
    template_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    template_version: int = Field(ge=1)
    language: Literal["en", "ru"]
    instructions: str = Field(default="", max_length=4000, repr=False)
    parent_job_id: UUID | None = None
    refresh_inputs: bool = False
    disclosure_version: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def explicit_revision(self):
        if (self.revision == 1) != (self.parent_job_id is None):
            raise ValueError("a revision needs a parent job; the initial request does not")
        if self.parent_job_id == self.job_id:
            raise ValueError("a revision cannot be its own parent")
        return self


class OwnerAnswer(WireModel):
    answer_id: UUID
    question_job_id: UUID
    questions: list[str] = Field(min_length=1, max_length=20)
    text: str = Field(min_length=1, max_length=4000, repr=False)
    confirmed: Literal[True]
    recorded_at: datetime

    @field_validator("recorded_at")
    @classmethod
    def aware(cls, value):
        return utc_timestamp(value)


class DraftRequestV2(DraftRequest):
    owner_answers: list[OwnerAnswer] = Field(min_length=1, max_length=20)


class DraftRequestV3(DraftRequestV2):
    owner_answers: list[OwnerAnswer] = Field(default_factory=list, max_length=20)
    refresh_preferences: bool = False


class DraftRequestV4(DraftRequestV3):
    """General-origin request; the required marker survives JSON persistence."""

    request_version: Literal[4]
    context: ApplicationContextV2


def parse_draft_request(raw):
    model = (
        DraftRequestV4
        if "request_version" in raw
        else DraftRequestV3
        if "refresh_preferences" in raw
        else DraftRequestV2
        if "owner_answers" in raw
        else DraftRequest
    )
    return model.model_validate_json(json.dumps(raw))


DraftState = Literal[
    "queued", "tailoring", "compiling", "ready", "waiting_information", "waiting_access", "failed"
]


class DraftProgress(JobIdentity):
    state_version: int = Field(ge=1)
    state: DraftState
    questions: list[str] = Field(default_factory=list, max_length=20)
    error_code: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,80}$")


class DraftProgressV2(DraftProgress):
    wait_until: datetime

    @field_validator("wait_until")
    @classmethod
    def aware(cls, value):
        return utc_timestamp(value)


class ArtifactMetadata(WireModel):
    artifact_id: UUID
    owner_id: str = Field(min_length=1, max_length=100)
    job_id: UUID
    kind: Literal["pdf", "latex", "template", "facts", "inference", "diagnostics"]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=1, le=52428800)
    filename: str = Field(min_length=1, max_length=200)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def aware_time(cls, value):
        return utc_timestamp(value)

    @field_validator("filename")
    @classmethod
    def basename_only(cls, value):
        if any(c in value for c in "/\\\x00\r\n") or value in {".", ".."}:
            raise ValueError("artifact filename must be a basename")
        return value


class DraftCompleted(JobIdentity):
    state_version: int = Field(ge=1)
    artifacts: list[ArtifactMetadata] = Field(min_length=2, max_length=2)
    changes: list[str] = Field(default_factory=list, max_length=30)
    unsupported_requirements: list[str] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def complete_artifacts(self):
        if {a.kind for a in self.artifacts} != {"pdf", "latex"} or any(
            a.owner_id != self.owner_id or a.job_id != self.job_id for a in self.artifacts
        ):
            raise ValueError("completed job requires its own PDF and LaTeX bundle")
        if any(len(text) > 1000 for text in self.changes + self.unsupported_requirements):
            raise ValueError("result summary exceeds limits")
        return self


class DraftFailed(JobIdentity):
    state_version: int = Field(ge=1)
    error_code: str = Field(pattern=r"^[a-z0-9_]{1,80}$")


class MatchFeedback(WireModel):
    feedback_id: UUID
    owner_id: str = Field(min_length=1, max_length=100)
    vacancy_id: UUID
    vacancy_version: int = Field(gt=0)
    profile_id: str = Field(min_length=1, max_length=100)
    profile_version: int = Field(gt=0)
    reason: Literal["specialization", "location", "seniority", "evidence", "other"]
    note: str = Field(default="", max_length=2000, repr=False)
    withdrawn: bool = False
    recorded_at: datetime

    @field_validator("recorded_at")
    @classmethod
    def aware_time(cls, value):
        return utc_timestamp(value)


def drop_legacy_template_fields(value):
    """Accept and ignore the retired template `market` and `job_family` fields.

    Older producers and stored template files carry them; the template ID now names the
    CV kind on its own.
    """
    if isinstance(value, dict) and ("market" in value or "job_family" in value):
        if value.get("market", "international") not in {"international", "russia"}:
            raise ValueError("invalid legacy template market")
        if value.get("job_family", "cpp") not in {"cpp", "gamedev", "hft"}:
            raise ValueError("invalid legacy template family")
        value = {key: item for key, item in value.items() if key not in {"market", "job_family"}}
    return value


class TemplateChoice(WireModel):
    template_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    version: int = Field(gt=0)
    language: Literal["en", "ru"]

    _legacy_fields = model_validator(mode="before")(drop_legacy_template_fields)


class TemplateCatalog(WireModel):
    owner_id: str = Field(min_length=1, max_length=100)
    templates: list[TemplateChoice] = Field(max_length=100)

    @model_validator(mode="after")
    def unique_variants(self):
        keys = [(t.template_id, t.language) for t in self.templates]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate template language variant")
        return self


class FeedbackProfile(WireModel):
    profile_id: str = Field(min_length=1, max_length=100)
    profile_version: int = Field(gt=0)


class VacancyFeedback(WireModel):
    feedback_id: UUID
    owner_id: str = Field(min_length=1, max_length=100)
    vacancy_id: UUID
    vacancy_version: int = Field(gt=0)
    profile_versions: list[FeedbackProfile] = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=4000, repr=False)
    revision: int = Field(ge=1)
    withdrawn: bool = False
    recorded_at: datetime

    @field_validator("recorded_at")
    @classmethod
    def aware_recorded_at(cls, value):
        return utc_timestamp(value)

    @model_validator(mode="after")
    def distinct_profiles(self):
        if len({p.profile_id for p in self.profile_versions}) != len(self.profile_versions):
            raise ValueError("duplicate feedback profile")
        if not self.text.strip():
            raise ValueError("empty feedback")
        return self
