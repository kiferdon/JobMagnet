"""Version-one event serialization selected by the AMQP routing key."""

from datetime import datetime
import json
from typing import Generic, Literal, TypeVar
from uuid import UUID

from pydantic import Field, field_validator

from .base import WireModel, utc_timestamp
from .filtering import ProcessingDecision
from .content import (
    DescriptionRequest,
    DescriptionResult,
    DescriptionRequestV2,
    DescriptionResultV2,
    VacancyContent,
    CustomDescriptionRequest,
    CustomDescriptionResult,
)
from .live import EvaluationV2, PublicationV2
from .scored import EvaluationV3
from .semantic import (
    ApiVacancyContent,
    ApiVacancyContentV2,
    EvaluationV4,
    EvaluationV5,
    EvaluationV6,
    EvaluationV7,
    EvaluationV8,
)
from .hirify import HirifyWebhookJob
from .application_links import ApplicationLinkRequest, ApplicationLinkResolved
from .feedback_learning import FeedbackInterpreted
from .assistant import OwnerPreferenceChanged, OwnerPreferenceApplied
from .search_settings import OwnerSearchSettingsChanged
from .health import HealthReportComputed, HealthReportComputedV2, HealthReportRequested
from .incidents import READER_SCAN_ROUTE, ReaderScanIncident
from .matching import EvaluationPayload
from .publications import PublicationPayload
from .applications import (
    ApplicationContext,
    ApplicationContextV2,
    DraftRequest,
    DraftRequestV2,
    DraftRequestV3,
    DraftRequestV4,
    DraftProgress,
    DraftProgressV2,
    DraftCompleted,
    DraftFailed,
    MatchFeedback,
    VacancyFeedback,
    TemplateCatalog,
)

T = TypeVar("T", bound=WireModel)
MAX_EVENT_BYTES = 1024 * 1024


class EventEnvelope(WireModel, Generic[T]):
    event_id: UUID
    schema_version: Literal[1]
    occurred_at: datetime
    correlation_id: UUID
    payload: T

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_version(cls, value):
        if type(value) is not int or value != 1:
            raise ValueError("unsupported schema version")
        return value

    @field_validator("occurred_at")
    @classmethod
    def aware_time(cls, value):
        return utc_timestamp(value)


class EventEnvelopeV2(WireModel, Generic[T]):
    event_id: UUID
    schema_version: Literal[2]
    occurred_at: datetime
    correlation_id: UUID
    payload: T

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_version(cls, value):
        if type(value) is not int or value != 2:
            raise ValueError("unsupported schema version")
        return value

    @field_validator("occurred_at")
    @classmethod
    def aware_time(cls, value):
        return utc_timestamp(value)


class FailurePayload(WireModel):
    service: str
    failed_event_id: UUID
    attempts: int = Field(ge=0)
    error_code: str = Field(max_length=100)


class EventEnvelopeV3(EventEnvelopeV2[T], Generic[T]):
    schema_version: Literal[3]

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_version(cls, value):
        if type(value) is not int or value != 3:
            raise ValueError("unsupported schema version")
        return value


class EventEnvelopeV4(EventEnvelopeV3[T], Generic[T]):
    schema_version: Literal[4]

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_version(cls, value):
        if type(value) is not int or value != 4:
            raise ValueError("unsupported schema version")
        return value


class EventEnvelopeV5(EventEnvelopeV4[T], Generic[T]):
    schema_version: Literal[5]

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_version(cls, value):
        if type(value) is not int or value != 5:
            raise ValueError("unsupported schema version")
        return value


class EventEnvelopeV6(EventEnvelopeV5[T], Generic[T]):
    schema_version: Literal[6]

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_version(cls, value):
        if type(value) is not int or value != 6:
            raise ValueError("unsupported schema version")
        return value


class EventEnvelopeV7(EventEnvelopeV6[T], Generic[T]):
    schema_version: Literal[7]

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_version(cls, value):
        if type(value) is not int or value != 7:
            raise ValueError("unsupported schema version")
        return value


class EventEnvelopeV8(EventEnvelopeV7[T], Generic[T]):
    schema_version: Literal[8]

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_version(cls, value):
        if type(value) is not int or value != 8:
            raise ValueError("unsupported schema version")
        return value


ParsedEvent = (
    EventEnvelopeV8[EvaluationV8]
    | EventEnvelopeV7[EvaluationV7]
    | EventEnvelope[ProcessingDecision]
    | EventEnvelope[OwnerPreferenceChanged]
    | EventEnvelope[OwnerPreferenceApplied]
    | EventEnvelope[OwnerSearchSettingsChanged]
    | EventEnvelope[HealthReportRequested]
    | EventEnvelope[HealthReportComputed]
    | EventEnvelopeV2[HealthReportComputedV2]
    | EventEnvelope[ReaderScanIncident]
    | EventEnvelopeV6[EvaluationV6]
    | EventEnvelopeV5[EvaluationV5]
    | EventEnvelope[FeedbackInterpreted]
    | EventEnvelope[ApplicationLinkRequest]
    | EventEnvelope[ApplicationLinkResolved]
    | EventEnvelope[ApplicationContext]
    | EventEnvelope[DraftRequest]
    | EventEnvelopeV2[DraftRequestV2]
    | EventEnvelopeV3[DraftRequestV3]
    | EventEnvelopeV4[DraftRequestV4]
    | EventEnvelope[DraftProgress]
    | EventEnvelopeV2[DraftProgressV2]
    | EventEnvelope[DraftCompleted]
    | EventEnvelope[DraftFailed]
    | EventEnvelope[MatchFeedback]
    | EventEnvelopeV2[VacancyFeedback]
    | EventEnvelope[PublicationPayload]
    | EventEnvelope[EvaluationPayload]
    | EventEnvelope[FailurePayload]
    | EventEnvelopeV2[PublicationV2]
    | EventEnvelopeV2[EvaluationV2]
    | EventEnvelopeV3[EvaluationV3]
    | EventEnvelopeV2[HirifyWebhookJob]
    | EventEnvelope[ApiVacancyContent]
    | EventEnvelopeV4[EvaluationV4]
    | EventEnvelopeV2[ApiVacancyContentV2]
    | EventEnvelopeV3[VacancyContent]
    | EventEnvelope[DescriptionRequest]
    | EventEnvelope[DescriptionResult]
    | EventEnvelopeV2[DescriptionRequestV2]
    | EventEnvelopeV2[DescriptionResultV2]
    | EventEnvelopeV2[ApplicationContextV2]
)

EVENT_MODELS = {
    "custom.description.requested": EventEnvelope[CustomDescriptionRequest],
    "custom.description.resolved": EventEnvelope[CustomDescriptionResult],
    "vacancy.description.requested": EventEnvelope[DescriptionRequest],
    "vacancy.description.resolved": EventEnvelope[DescriptionResult],
    "telegram.reference.requested": EventEnvelope[DescriptionRequest],
    "vacancy.processing.changed": EventEnvelope[ProcessingDecision],
    "owner.preference.changed": EventEnvelope[OwnerPreferenceChanged],
    "owner.preference.applied": EventEnvelope[OwnerPreferenceApplied],
    "owner.search-settings.changed": EventEnvelope[OwnerSearchSettingsChanged],
    "health.report.requested": EventEnvelope[HealthReportRequested],
    "health.report.computed": EventEnvelope[HealthReportComputed],
    READER_SCAN_ROUTE: EventEnvelope[ReaderScanIncident],
    "vacancy.feedback.interpreted": EventEnvelope[FeedbackInterpreted],
    "vacancy.application-link.requested": EventEnvelope[ApplicationLinkRequest],
    "vacancy.application-link.resolved": EventEnvelope[ApplicationLinkResolved],
    "vacancy.application-context.ready": EventEnvelope[ApplicationContext],
    "application.templates.ready": EventEnvelope[TemplateCatalog],
    "application.draft.requested": EventEnvelope[DraftRequest],
    "application.draft.progress": EventEnvelope[DraftProgress],
    "application.draft.completed": EventEnvelope[DraftCompleted],
    "application.draft.failed": EventEnvelope[DraftFailed],
    "vacancy.match-feedback.recorded": EventEnvelope[MatchFeedback],
    "vacancy.content.ready": EventEnvelope[ApiVacancyContent],
    "publication.observed": EventEnvelope[PublicationPayload],
    "vacancy.evaluated": EventEnvelope[EvaluationPayload],
    "processing.failed": EventEnvelope[FailurePayload],
}


V2_MODELS = {
    "health.report.computed": EventEnvelopeV2[HealthReportComputedV2],
    "vacancy.description.requested": EventEnvelopeV2[DescriptionRequestV2],
    "vacancy.description.resolved": EventEnvelopeV2[DescriptionResultV2],
    "vacancy.application-context.ready": EventEnvelopeV2[ApplicationContextV2],
    "application.draft.requested": EventEnvelopeV2[DraftRequestV2],
    "application.draft.progress": EventEnvelopeV2[DraftProgressV2],
    "vacancy.match-feedback.recorded": EventEnvelopeV2[VacancyFeedback],
    "vacancy.content.ready": EventEnvelopeV2[ApiVacancyContentV2],
    "publication.observed": EventEnvelopeV2[PublicationV2],
    "publication.enrichment.requested": EventEnvelopeV2[PublicationV2],
    "publication.enriched": EventEnvelopeV2[PublicationV2],
    "hirify.webhook": EventEnvelopeV2[HirifyWebhookJob],
    "vacancy.evaluated": EventEnvelopeV2[EvaluationV2],
}

V3_MODELS = {
    "vacancy.content.ready": EventEnvelopeV3[VacancyContent],
    "vacancy.evaluated": EventEnvelopeV3[EvaluationV3],
    "application.draft.requested": EventEnvelopeV3[DraftRequestV3],
}
V4_MODELS = {
    "vacancy.evaluated": EventEnvelopeV4[EvaluationV4],
    "application.draft.requested": EventEnvelopeV4[DraftRequestV4],
}
V5_MODELS = {"vacancy.evaluated": EventEnvelopeV5[EvaluationV5]}


V6_MODELS = {"vacancy.evaluated": EventEnvelopeV6[EvaluationV6]}
V7_MODELS = {"vacancy.evaluated": EventEnvelopeV7[EvaluationV7]}
V8_MODELS = {"vacancy.evaluated": EventEnvelopeV8[EvaluationV8]}


def decode_event(body: bytes, routing_key: str) -> ParsedEvent:
    if len(body) > MAX_EVENT_BYTES:
        raise ValueError("serialized event exceeds the wire-size limit")
    try:
        raw = json.loads(body)
        version = raw.get("schema_version")
    except (ValueError, AttributeError):
        raise ValueError("invalid event envelope") from None
    if type(version) is not int or version not in (1, 2, 3, 4, 5, 6, 7, 8):
        raise ValueError("unsupported schema version")
    model = {
        1: EVENT_MODELS,
        2: V2_MODELS,
        3: V3_MODELS,
        4: V4_MODELS,
        5: V5_MODELS,
        6: V6_MODELS,
        7: V7_MODELS,
        8: V8_MODELS,
    }[version].get(routing_key)
    if model is None:
        raise ValueError("unsupported event route/version")
    return model.model_validate_json(body)


def encode_event(event: ParsedEvent) -> bytes:
    body = json.dumps(
        event.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    if len(body) > MAX_EVENT_BYTES:
        raise ValueError("serialized event exceeds the wire-size limit")
    return body
