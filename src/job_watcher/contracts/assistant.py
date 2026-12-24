"""Typed conversational operations and durable, versioned owner rule contracts."""

import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, Union
from uuid import UUID

from pydantic import Field, WithJsonSchema, model_validator, field_validator, create_model

from .base import WireModel, utc_timestamp
from .live import LiveCriterion, WorkEligibility, FIELD_OPERATORS
from .publications import Compensation
from .search_policy import WorkOptionsPolicy


class Action(WireModel):
    key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,40}$")


class AnswerAction(Action):
    kind: Literal["answer"]
    text: str = Field(min_length=1, max_length=10000, repr=False)
    evidence_refs: list[str] = Field(default_factory=list, max_length=30)


class RuntimeAction(Action):
    kind: Literal["runtime_status"]
    topic: Literal["models", "status", "profiles", "sources", "tasks", "preferences"]


class QueryMatchesAction(Action):
    kind: Literal["query_matches"]
    limit: int = Field(default=5, ge=1, le=20)
    sort: Literal["newest", "score"] = "newest"
    profile: str | None = Field(default=None, max_length=100)
    query: str = Field(default="", max_length=200)
    min_score: str | None = Field(default=None, pattern=r"^(0(?:\.\d{1,2})?|1(?:\.0{1,2})?)$")


class PrepareCustomJobAction(Action):
    kind: Literal["prepare_custom_job"]
    url: str = Field(max_length=2048)

    @field_validator("url")
    @classmethod
    def public_url(cls, value):
        from .company import public_web_url
        from job_watcher.domain.identity import normalize_job_url

        if public_web_url(value) is None:
            raise ValueError("job URL must be public HTTP(S)")
        return normalize_job_url(value)


class SendJobCardAction(Action):
    kind: Literal["send_job_card"]
    vacancy_id: UUID | None = None
    vacancy_version: int | None = Field(default=None, ge=1)
    url: str | None = Field(default=None, max_length=4000, repr=False)
    query: str = Field(default="", max_length=200, repr=False)

    @field_validator("query")
    @classmethod
    def trimmed_query(cls, value):
        return value.strip()

    @field_validator("url")
    @classmethod
    def job_url(cls, value):
        from job_watcher.domain.identity import normalize_job_url

        return normalize_job_url(value) if value is not None else None

    @model_validator(mode="after")
    def exact_target(self):
        if sum((self.vacancy_id is not None, self.url is not None, bool(self.query))) != 1:
            raise ValueError("choose one job ID, URL or search phrase")
        if self.vacancy_version is not None and self.vacancy_id is None:
            raise ValueError("a job version requires its vacancy ID")
        return self


class PreferenceAction(Action):
    kind: Literal["change_preference"]
    domain: Literal["matching", "cv"]
    scope: Literal["global", "profile", "template", "request"]
    target: str | None = Field(default=None, max_length=100)
    text: str = Field(min_length=1, max_length=800, repr=False)
    mode: Literal["hard", "soft", "presentation"]
    operation: Literal["upsert", "remove"] = "upsert"
    supersedes: list[UUID] = Field(default_factory=list, max_length=20)

    @model_validator(mode="before")
    @classmethod
    def legacy_family_scope(cls, value):
        """The retired CV `family` scope named what is now the template ID."""
        if isinstance(value, dict) and value.get("scope") == "family":
            value = {**value, "scope": "template"}
        return value

    @model_validator(mode="after")
    def scoped_domain(self):
        if (self.scope == "global") != (self.target is None):
            raise ValueError("non-global rules require a target")
        if self.domain == "matching" and (
            self.scope not in {"global", "profile"} or self.mode == "presentation"
        ):
            raise ValueError("invalid matching preference scope")
        if self.domain == "cv" and (self.scope == "profile" or self.mode != "presentation"):
            raise ValueError("CV rules are presentation preferences")
        if self.scope == "template" and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.target):
            raise ValueError("invalid CV template ID")
        if self.scope == "request":
            UUID(self.target)
        if not self.text.strip():
            raise ValueError("empty preference")
        return self


class ReviseCVAction(Action):
    kind: Literal["revise_cv"]
    session_id: UUID
    job_id: UUID
    instructions: str = Field(min_length=1, max_length=4000, repr=False)


_EQUIVALENT_PAIRS_SCHEMA = {
    "type": "array",
    "maxItems": 20,
    "items": {
        "type": "object",
        "properties": {
            "currency": {"type": "string", "minLength": 3, "maxLength": 3},
            "amount": {"type": "string"},
        },
        "required": ["currency", "amount"],
        "additionalProperties": False,
    },
}


class AssistantCompensation(Compensation):
    """Strict provider schemas reject free-form maps, so the model lists equivalents as
    currency/amount pairs; validation restores the ordinary currency map."""

    equivalents: Annotated[dict[str, Decimal], WithJsonSchema(_EQUIVALENT_PAIRS_SCHEMA)] = Field(
        default_factory=dict, max_length=20, exclude_if=lambda value: not value
    )

    @field_validator("equivalents", mode="before")
    @classmethod
    def valid_equivalents(cls, value):
        if isinstance(value, list):
            pairs = {}
            for item in value:
                if not isinstance(item, dict) or set(item) != {"currency", "amount"}:
                    raise ValueError("equivalents must list currency/amount pairs")
                if item["currency"] in pairs:
                    raise ValueError("an equivalent currency repeats")
                pairs[item["currency"]] = item["amount"]
            value = pairs
        return Compensation.valid_equivalents(value)


# Model output must select a field's supported operator and operand shape together.
# Reuse the domain predicates so local validation remains authoritative.
_criterion_models = tuple(
    create_model(
        "Assistant" + "".join(part.title() for part in name.split("_")) + "Criterion",
        __base__=LiveCriterion,
        field=(Literal[name], ...),
        operator=(Literal[operator], operator),
        operand=(
            WorkOptionsPolicy
            if name == "work_options"
            else WorkEligibility
            if name == "work_eligibility"
            else AssistantCompensation
            if name == "compensation"
            else Decimal
            if operator == "at_most"
            else list[str],
            ...,
        ),
    )
    for name, operator in FIELD_OPERATORS.items()
)
AssistantCriterion = Annotated[Union[_criterion_models], Field(discriminator="field")]


class ProfileAction(Action):
    kind: Literal["propose_profile"]
    operation: Literal["create", "update"] = "create"
    profile_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1, max_length=200)
    professional_focus: str = Field(min_length=1, max_length=2000)
    required: list[AssistantCriterion] = Field(min_length=1, max_length=30)
    preferences: list[AssistantCriterion] = Field(default_factory=list, max_length=30)
    stop_factors: list[AssistantCriterion] = Field(default_factory=list, max_length=30)
    unknown_policy: Literal["potential", "reject"] = "potential"
    cv_references: list[str] = Field(default_factory=list, max_length=20)


class PolicyAction(Action):
    kind: Literal["propose_search_policy"]
    work_options: WorkOptionsPolicy
    required: list[AssistantCriterion] = Field(default_factory=list, max_length=30)
    preferences: list[AssistantCriterion] = Field(default_factory=list, max_length=30)
    stop_factors: list[AssistantCriterion] = Field(default_factory=list, max_length=30)


class TemplateProposalAction(Action):
    kind: Literal["propose_template_edit"]
    session_id: UUID
    job_id: UUID
    instructions: str = Field(min_length=1, max_length=4000, repr=False)


class SourceAction(Action):
    kind: Literal["propose_source"]
    address: str = Field(pattern=r"^@[A-Za-z0-9_]{5,32}$")
    enabled: bool = True
    review_confirmation_id: UUID | None = None


class SettingAction(Action):
    kind: Literal["propose_setting"]
    setting: Literal[
        "assistant.model",
        "assistant.reasoning",
        "codex.model",
        "codex.reasoning",
        "writer.model",
        "writer.reasoning",
        "writer.validation_model",
        "writer.validation_reasoning",
        "match_thresholds.soft",
        "match_thresholds.hard",
        "digest_schedule.enabled",
        "digest_schedule.time",
        "digest_schedule.weekdays",
        "urgent_override_quiet_hours",
    ]
    value: str | bool | list[int]


READ_SERVICES = ("matcher", "telegram_bot", "application_writer")


class ReadDataAction(Action):
    """One read-only SQL statement over the owning service's assistant views."""

    kind: Literal["read_data"]
    service: Literal["matcher", "telegram_bot", "application_writer"]
    sql: str = Field(min_length=1, max_length=4000, repr=False)
    purpose: str = Field(min_length=1, max_length=200)


class ShowResultsAction(Action):
    """Render rows saved by an earlier read in this task; rows are never retyped."""

    kind: Literal["show_results"]
    read_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,40}$")
    format: Literal["list", "digest", "cards"] = "list"
    title: str = Field(min_length=1, max_length=200)
    columns: list[str] | None = Field(default=None, max_length=20)
    limit: int | None = Field(default=None, ge=1, le=100)

    @field_validator("columns")
    @classmethod
    def column_names(cls, value):
        if value is not None and any(not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", v) for v in value):
            raise ValueError("invalid result column name")
        return value


class BriefAction(Action):
    kind: Literal["record_task_brief"]
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=10000, repr=False)


AssistantAction = Annotated[
    AnswerAction
    | RuntimeAction
    | QueryMatchesAction
    | PrepareCustomJobAction
    | SendJobCardAction
    | PreferenceAction
    | ReviseCVAction
    | ProfileAction
    | SourceAction
    | PolicyAction
    | TemplateProposalAction
    | SettingAction
    | BriefAction
    | ReadDataAction
    | ShowResultsAction,
    Field(discriminator="kind"),
]


class AssistantPlan(WireModel):
    actions: list[AssistantAction] = Field(max_length=10)
    question: str | None = Field(default=None, max_length=1000)
    # True asks the worker to run this plan's reads and call the model again.
    needs_results: bool = False

    @model_validator(mode="after")
    def coherent(self):
        if len({a.key for a in self.actions}) != len(self.actions):
            raise ValueError("duplicate action key")
        if self.needs_results and (
            not self.actions
            or any(a.kind != "read_data" for a in self.actions)
            or self.question is not None
        ):
            raise ValueError("a plan that needs results contains only reads")
        if self.question is not None and not self.question.strip():
            raise ValueError("empty clarification")
        if not self.actions and not self.question:
            raise ValueError("an interpretation must answer, act or clarify")
        return self


class OwnerPreferenceRule(WireModel):
    action_id: UUID
    text: str = Field(min_length=1, max_length=800, repr=False)
    mode: Literal["hard", "soft", "presentation"]


class OwnerPreferenceChanged(WireModel):
    action_id: UUID
    owner_id: str = Field(min_length=1, max_length=100)
    revision: int = Field(gt=0)
    preference: PreferenceAction
    rules: list[OwnerPreferenceRule] = Field(max_length=100)
    origin_update_id: int = Field(ge=0)
    occurred_at: datetime

    @field_validator("occurred_at")
    @classmethod
    def utc(cls, value):
        return utc_timestamp(value)

    @model_validator(mode="after")
    def valid_snapshot(self):
        ids = [r.action_id for r in self.rules]
        if len(set(ids)) != len(ids) or set(ids) & set(self.preference.supersedes):
            raise ValueError("Duplicate or superseded snapshot rule")
        allowed = {"hard", "soft"} if self.preference.domain == "matching" else {"presentation"}
        if any(rule.mode not in allowed for rule in self.rules):
            raise ValueError("Rule mode differs from preference domain")
        own = [r for r in self.rules if r.action_id == self.action_id]
        if self.preference.operation == "upsert":
            if (
                len(own) != 1
                or own[0].text != self.preference.text
                or own[0].mode != self.preference.mode
            ):
                raise ValueError("Snapshot does not include the accepted preference")
        elif own:
            raise ValueError("Removed action cannot be an active rule")
        return self


class OwnerPreferenceApplied(WireModel):
    action_id: UUID
    owner_id: str
    domain: Literal["matching", "cv"]
    scope: str
    revision: int = Field(gt=0)
    state: Literal["applied", "rejected", "superseded"]
    error_code: str | None = Field(default=None, max_length=100)


class ProjectChangeManifest(WireModel):
    proposal_id: UUID
    task_id: UUID
    owner_id: str
    revision: int = Field(gt=0)
    action: ProfileAction | SourceAction | SettingAction | PolicyAction
    bundle_id: UUID
    base_hashes: dict[str, str]
    target_hashes: dict[str, str]
    affected_services: list[str]
    running_images: dict[str, str]
    checks: list[str]
    summary: str = Field(max_length=2000)
