import json
import unittest
from datetime import timedelta
from uuid import uuid4

from job_watcher.contracts.events import decode_event, encode_event
from job_watcher.contracts.publications import PublicationInput, content_hash
from tests.helpers import make_publication, publication_data


class ContractTests(unittest.TestCase):
    def event_body(self, **overrides):
        pub = make_publication()
        payload = pub.model_dump(mode="json")
        payload.update(source_type="telegram", content_hash=content_hash(pub))
        value = {
            "event_id": str(uuid4()),
            "schema_version": 1,
            "occurred_at": "2026-10-20T13:00:00+05:00",
            "correlation_id": str(uuid4()),
            "payload": payload,
        }
        value.update(overrides)
        return json.dumps(value).encode()

    def test_envelope_roundtrip_normalizes_aware_time_to_utc(self):
        event = decode_event(self.event_body(), "publication.observed")
        self.assertEqual(event.occurred_at.isoformat(), "2026-10-20T08:00:00+00:00")
        self.assertEqual(decode_event(encode_event(event), "publication.observed"), event)

    def test_discovery_time_does_not_change_content_hash(self):
        pub = make_publication()
        later = pub.model_copy(update={"discovered_at": pub.discovered_at + timedelta(days=1)})
        self.assertEqual(content_hash(pub), content_hash(later))
        self.assertNotEqual(
            content_hash(pub), content_hash(pub.model_copy(update={"text": "Changed"}))
        )

    def test_invalid_revisions_unknown_fields_and_naive_times_are_rejected(self):
        for updates in [
            {"source_revision": True},
            {"source_revision": 0},
            {"source_revision": -1},
            {"unexpected": "field"},
            {"discovered_at": "2026-10-20T08:00:00"},
        ]:
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                PublicationInput.model_validate_json(json.dumps(publication_data(**updates)))

    def test_unsupported_or_boolean_schema_versions_fail(self):
        for version in [0, 2, True, "1"]:
            with self.subTest(version=version), self.assertRaises(ValueError):
                decode_event(self.event_body(schema_version=version), "publication.observed")

    def test_unknown_route_and_unknown_envelope_field_fail(self):
        with self.assertRaises(ValueError):
            decode_event(self.event_body(), "unknown.route")
        with self.assertRaises(ValueError):
            decode_event(self.event_body(unexpected="x"), "publication.observed")

    def test_missing_schema_version_is_rejected(self):
        body = json.loads(self.event_body())
        del body["schema_version"]
        with self.assertRaises(ValueError):
            decode_event(json.dumps(body).encode(), "publication.observed")

    def test_missing_and_known_empty_skills_remain_distinct(self):
        self.assertIsNone(make_publication(facts={}).facts.skills)
        self.assertEqual(make_publication(facts={"skills": []}).facts.skills, [])

    def test_ats_identity_requires_namespace_and_job_id_together(self):
        with self.assertRaises(ValueError):
            make_publication(ats_namespace=None)

    def test_caller_cannot_spoof_content_hash(self):
        with self.assertRaises(ValueError):
            make_publication(content_hash="0" * 64)
