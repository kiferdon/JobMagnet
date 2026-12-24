"""Original URLs supplement source identity; ambiguous links never replace it."""

from datetime import UTC, datetime
import unittest
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelopeV2, decode_event, encode_event
from job_watcher.contracts.semantic import ApiVacancyContentV2
from job_watcher.web_reader.vacancy_links import extract_original_vacancy_url


class VacancyLinkTests(unittest.TestCase):
    def test_unique_explicit_original_link_is_preferred(self):
        self.assertEqual(
            extract_original_vacancy_url(
                {
                    "description_format": "html",
                    "description": '<a href="https://jobs.example.org/42">Original vacancy</a>'
                    '<a href="https://example.org/careers">Careers</a>',
                }
            ),
            "https://jobs.example.org/42",
        )
        self.assertEqual(
            extract_original_vacancy_url(
                {
                    "description_format": "markdown",
                    "description": "[Источник вакансии](https://jobs.example.org/42)",
                }
            ),
            "https://jobs.example.org/42",
        )

    def test_ambiguous_private_and_undocumented_links_are_not_guessed(self):
        for description in (
            "[Original vacancy](https://one.example.org/1) [Original vacancy](https://two.example.org/2)",
            "[Original vacancy](http://127.0.0.1/secret)",
            "[Company careers](https://example.org/careers)",
            "[Original vacancy](https://hirify.me/jobs/42)",
        ):
            with self.subTest(description=description):
                self.assertIsNone(extract_original_vacancy_url({"description": description}))
        self.assertIsNone(extract_original_vacancy_url({"source_url": "https://example.org/42"}))

    def test_source_content_v2_preserves_canonical_hirify_identity(self):
        content = ApiVacancyContentV2(
            application_url="https://hirify.me/jobs/42",
            original_url="https://jobs.example.org/42",
            text="C++ vacancy",
            fetched_at=datetime(2026, 10, 28, tzinfo=UTC),
        )
        event = EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            correlation_id=uuid4(),
            occurred_at=content.fetched_at,
            payload=content,
        )
        restored = decode_event(encode_event(event), "vacancy.content.ready").payload
        self.assertEqual(restored.application_url, "https://hirify.me/jobs/42")
        self.assertEqual(restored.original_url, "https://jobs.example.org/42")
        with self.assertRaises(ValueError):
            ApiVacancyContentV2(
                application_url="https://hirify.me/jobs/42",
                text="C++ vacancy",
                fetched_at=content.fetched_at,
                content_sha256="0" * 64,
            )
