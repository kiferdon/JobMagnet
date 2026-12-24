import json
import unittest
from uuid import uuid4

from job_watcher.contracts.events import decode_event, encode_event
from tests.live_helpers import live_publication_data


class LiveContractTests(unittest.TestCase):
    def body(self, **changes):
        value = {
            "event_id": str(uuid4()),
            "schema_version": 2,
            "occurred_at": "2026-10-23T11:00:00+05:00",
            "correlation_id": str(uuid4()),
            "payload": live_publication_data(),
        }
        value.update(changes)
        return json.dumps(value).encode()

    def test_v2_roundtrip_preserves_both_links_and_normalizes_utc(self):
        event = decode_event(self.body(), "publication.observed")
        self.assertEqual(event.schema_version, 2)
        self.assertEqual(event.occurred_at.isoformat(), "2026-10-23T06:00:00+00:00")
        self.assertEqual(event.payload.publication_url, "https://t.me/example/101")
        self.assertEqual(event.payload.application_url, "https://careers.example.test/jobs/42")
        self.assertEqual(decode_event(encode_event(event), "publication.observed"), event)

    def test_strict_version_and_payload_validation(self):
        for version in [True, "2", 3, 0]:
            with self.subTest(version=version), self.assertRaises(ValueError):
                decode_event(self.body(schema_version=version), "publication.observed")
        for changes in [
            {"source_revision": True},
            {"discovered_at": "2026-10-23T06:00:00"},
            {"application_url": "https://user:secret@example.test/jobs/1"},
            {"content_hash": "spoofed"},
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                decode_event(
                    self.body(payload=live_publication_data(**changes)), "publication.observed"
                )

    def test_discovery_time_does_not_revise_raw_content(self):
        a = decode_event(self.body(), "publication.observed").payload
        b = decode_event(
            self.body(payload=live_publication_data(discovered_at="2026-10-24T06:00:00Z")),
            "publication.observed",
        ).payload
        self.assertEqual(a.content_hash, b.content_hash)

    def test_oversize_v2_event_cannot_enter_outbox(self):
        event = decode_event(self.body(), "publication.observed")
        oversized = event.model_copy(
            update={"payload": event.payload.model_copy(update={"text": "漢" * 500000})}
        )
        with self.assertRaises(ValueError):
            encode_event(oversized)

    def test_v1_payload_is_not_reinterpreted_as_v2(self):
        from tests.unit.test_contracts import ContractTests

        legacy = ContractTests().event_body()
        event = decode_event(legacy, "publication.observed")
        self.assertEqual(event.schema_version, 1)
        self.assertFalse(hasattr(event.payload, "publication_url"))
        with self.assertRaises(ValueError):
            decode_event(self.body(payload=json.loads(legacy)["payload"]), "publication.observed")
