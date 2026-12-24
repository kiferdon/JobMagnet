"""Application events preserve identity, privacy boundaries and explicit versions."""

from datetime import UTC, datetime
import json
import unittest
from uuid import uuid4

from job_watcher.config_live import LiveConfig
from job_watcher.config_writer import WriterSettings
from job_watcher.contracts.applications import (
    ApplicationContext,
    DraftRequest,
    source_content_reference,
)
from job_watcher.contracts.events import EventEnvelope, decode_event, encode_event


class ApplicationContractTests(unittest.TestCase):
    def test_writer_lease_covers_inference_compilation_and_one_repair(self):
        with self.assertRaises(ValueError):
            WriterSettings(lease_seconds=400)

    def request(self, **updates):
        context = ApplicationContext(
            vacancy_id=uuid4(),
            vacancy_version=1,
            content=source_content_reference("hello", "https://hirify.me/jobs/123"),
            fetched_at=datetime(2026, 10, 28, tzinfo=UTC),
            original_url="https://jobs.example.org/jobs/123",
        )
        values = dict(
            owner_id="42",
            session_id=uuid4(),
            job_id=uuid4(),
            revision=1,
            context=context,
            template_id="cpp-en",
            template_version=1,
            language="en",
        )
        values.update(updates)
        return DraftRequest(**values)

    def test_application_events_round_trip_without_paths_or_binary(self):
        request = self.request()
        event = EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=datetime(2026, 10, 28, tzinfo=UTC),
            correlation_id=uuid4(),
            payload=request,
        )
        body = encode_event(event)
        restored = decode_event(body, "application.draft.requested")
        self.assertEqual(restored.payload, request)
        self.assertEqual(
            request.context.content.sha256,
            "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        )
        with self.assertRaises(ValueError):
            self.request(artifact_path="/private/resume.pdf")

    def test_naive_time_unknown_version_and_oversize_request_rejected(self):
        request = self.request()
        with self.assertRaises(ValueError):
            request.context.model_copy().model_validate(
                dict(request.context.model_dump(), fetched_at=datetime(2026, 10, 28))
            )
        with self.assertRaises(ValueError):
            self.request(instructions="x" * 4001)
        with self.assertRaises(ValueError):
            self.request(revision=2)
        with self.assertRaises(ValueError):
            decode_event(
                json.dumps(dict(schema_version=99)).encode(), "application.draft.requested"
            )

    def test_daily_caps_can_be_disabled_explicitly_without_disabling_other_limits(self):
        from job_watcher.contracts.semantic import CodexSettings

        for model, count_field in (
            (WriterSettings, "daily_request_limit"),
            (CodexSettings, "daily_batch_limit"),
        ):
            with self.subTest(model=model.__name__):
                settings = model.model_validate_json(
                    json.dumps({count_field: None, "daily_token_budget": None})
                )
                self.assertIsNone(settings.daily_token_budget)
                self.assertIsNone(getattr(settings, count_field))
                self.assertGreater(settings.max_attempts, 0)
                for field in (count_field, "daily_token_budget"):
                    for invalid in (0, -1):
                        with (
                            self.subTest(field=field, invalid=invalid),
                            self.assertRaises(ValueError),
                        ):
                            model.model_validate_json(json.dumps({field: invalid}))

    def test_writer_defaults_and_role_scoping(self):
        options = WriterSettings()
        self.assertFalse(options.enabled)
        with self.assertRaises(ValueError):
            WriterSettings(daily_request_limit=0)
        with self.assertRaises(ValueError):
            WriterSettings(daily_token_budget=0)
        with self.assertRaises(ValueError):
            LiveConfig(
                mode="live",
                role="telegram_reader",
                sources=[],
                profiles=[],
                writer=WriterSettings(enabled=True),
            )

    def test_untrusted_original_links_and_content_identities_rejected(self):
        request = self.request()
        for url in (
            "file:///etc/passwd",
            "https://user:secret@jobs.example.org/x",
            "http://127.0.0.1/x",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ApplicationContext(**dict(request.context.model_dump(), original_url=url))
        with self.assertRaises(ValueError):
            source_content_reference("hello", "https://jobs.example.org/123")


if __name__ == "__main__":
    unittest.main()
