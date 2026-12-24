"""General content preparation uses new wire versions; old versions stay strict."""

from datetime import UTC, datetime
import json
import unittest
from uuid import uuid4

from job_watcher.contracts.applications import (
    ApplicationContextV2,
    ContentReferenceV2,
    DraftRequest,
    DraftRequestV2,
    DraftRequestV3,
    DraftRequestV4,
    parse_draft_request,
)
from job_watcher.contracts.content import PublicationReference
from job_watcher.contracts.events import EventEnvelopeV4, decode_event, encode_event

NOW = datetime(2026, 11, 3, tzinfo=UTC)


def general_context(origin="telegram_post", **updates):
    source = PublicationReference(
        source_id="allowed", external_id="101", source_revision=1, content_hash="a" * 64
    )
    data = dict(
        vacancy_id=uuid4(),
        vacancy_version=1,
        fetched_at=NOW,
        content=ContentReferenceV2(
            origin=origin,
            canonical_url="telegram:allowed:101"
            if origin == "telegram_post"
            else "https://careers.example.org/jobs/42",
            sha256="b" * 64,
            source=source,
        ),
    )
    data.update(updates)
    return ApplicationContextV2(**data)


def general_request(context=None, **updates):
    values = dict(
        owner_id="123456",
        session_id=uuid4(),
        job_id=uuid4(),
        revision=1,
        context=context or general_context(),
        template_id="cpp-en",
        template_version=1,
        language="en",
        request_version=4,
    )
    values.update(updates)
    return DraftRequestV4(**values)


class GeneralApplicationContractTests(unittest.TestCase):
    def test_general_origins_round_trip_wire_and_persisted_marker(self):
        for origin in ("telegram_post", "original_page"):
            with self.subTest(origin=origin):
                request = general_request(general_context(origin))
                event = EventEnvelopeV4(
                    event_id=uuid4(),
                    schema_version=4,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=request,
                )
                restored = decode_event(encode_event(event), "application.draft.requested")
                self.assertEqual(restored.payload, request)
                parsed = parse_draft_request(request.model_dump(mode="json"))
                self.assertIs(type(parsed), DraftRequestV4)
                self.assertEqual(parsed.context.content.origin, origin)

    def test_legacy_request_models_refuse_general_origins_and_v4_marker(self):
        raw = general_request().model_dump(mode="json")
        for model in (DraftRequest, DraftRequestV2, DraftRequestV3):
            with self.subTest(model=model.__name__), self.assertRaises(ValueError):
                model.model_validate_json(json.dumps(raw))

    def test_v4_marker_is_required_and_unknown_marker_cannot_downgrade(self):
        raw = general_request().model_dump(mode="json")
        del raw["request_version"]
        with self.assertRaises(ValueError):
            DraftRequestV4.model_validate_json(json.dumps(raw))
        raw["request_version"] = 5
        with self.assertRaises(ValueError):
            parse_draft_request(raw)

    def test_partial_general_context_and_wrong_post_key_are_refused(self):
        raw = general_request().model_dump(mode="json")
        for key, value in [
            ("quality", "post_fallback"),
            ("quality", "fragment"),
            ("canonical_url", "telegram:other:101"),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                modified = json.loads(json.dumps(raw))
                modified["context"]["content"][key] = value
                parse_draft_request(modified)
