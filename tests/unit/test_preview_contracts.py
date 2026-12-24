import json
import unittest
from datetime import UTC, datetime
from uuid import uuid4

from tests.live_helpers import make_live_evaluation


def evaluation_data():
    data = make_live_evaluation().model_dump(mode="json")
    for result in data["profile_results"]:
        result.update(
            evaluator_version="codex-batch-v4",
            score="0.70",
            coverage="1.00",
            score_state="scored",
            breakdown=[],
            explanation="Synthetic fit.",
            evidence=[],
            model="synthetic",
            content_quality="complete",
        )
    data["content_origin"] = "original_page"
    return data


class PreviewContractTests(unittest.TestCase):
    def test_hirify_salary_header_requires_verified_origin(self):
        from job_watcher.matcher.preview import build_preview

        text = "Role: Unreal Developer\nSalary: 40000–60000 RUB\n\nHirify description:\nЗарплата: 40 000 - 60 000 (на руки)"
        url = "https://hirify.me/jobs/123-unreal-developer"
        self.assertIsNone(build_preview(text, url).compensation)
        self.assertIsNone(build_preview(text, url, content_origin="telegram_post").compensation)
        preview = build_preview(text, url, content_origin="hirify_api")
        self.assertEqual(preview.compensation.value, "40000–60000 RUB")
        self.assertEqual(
            text[preview.compensation.start : preview.compensation.end], "40000–60000 RUB"
        )

    def test_source_body_preview_roundtrips_v8_without_widening_legacy_wire(self):
        from job_watcher.contracts.events import EventEnvelopeV8, decode_event, encode_event
        from job_watcher.contracts.semantic import EvaluationV7, EvaluationV8
        from job_watcher.matcher.preview import build_preview

        data = evaluation_data()
        data["preview"] = build_preview(
            "Technical Lead\nExampleCo\nWork arrangement: remote",
            "https://jobs.example.test/42",
        ).model_dump(mode="json")
        value = EvaluationV8.model_validate_json(json.dumps(data))
        event = EventEnvelopeV8(
            event_id=uuid4(),
            schema_version=8,
            occurred_at=datetime.now(UTC),
            correlation_id=uuid4(),
            payload=value,
        )
        decoded = decode_event(encode_event(event), "vacancy.evaluated")
        self.assertEqual(decoded.payload.preview.role.value, "Technical Lead")
        self.assertEqual(decoded.payload.preview.company.value, "ExampleCo")
        self.assertEqual(decoded.payload.facts.role, data["facts"]["role"])
        with self.assertRaises(ValueError):
            EvaluationV7.model_validate_json(json.dumps(data))

    def test_preview_pins_exact_body_hash_and_preserves_all_work_options(self):
        from hashlib import sha256
        from job_watcher.matcher.preview import build_preview

        text = "ExampleCo\nSoftware Architect\nФормат работы: удалённо или гибрид или офис"
        value = build_preview(text, "telegram:allowed:101")
        self.assertEqual(value.content_sha256, sha256(text.encode()).hexdigest())
        self.assertEqual(
            [x.value for x in value.work_arrangements], ["remote", "hybrid", "on_site"]
        )
        self.assertEqual(text[value.company.start : value.company.end], value.company.value)

    def test_hirify_preview_is_explicit_v8_origin_and_not_a_v7_original_page(self):
        from job_watcher.contracts.semantic import EvaluationV7, EvaluationV8

        data = evaluation_data()
        data["content_origin"] = "hirify_api"
        self.assertEqual(
            EvaluationV8.model_validate_json(json.dumps(data)).content_origin, "hirify_api"
        )
        with self.assertRaises(ValueError):
            EvaluationV7.model_validate_json(json.dumps(data))

    def test_invalid_preview_offsets_and_unsafe_content_keys_are_rejected(self):
        from job_watcher.contracts.preview import PreviewText, VacancyPreview

        with self.assertRaises(ValueError):
            PreviewText(value="Engineer", start=0, end=2)
        for key in ["file:///private/data", "https://127.0.0.1/job", "telegram:missing"]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                VacancyPreview(content_key=key, content_sha256="a" * 64)

    def test_validated_model_display_quotes_take_precedence_with_exact_spans(self):
        from job_watcher.matcher.preview import build_preview

        text = "#jobs\nПрограммист игрового AI\n1С Гейм Студиос\nОпыт: 3 года"
        url = "https://jobs.example.test/42"
        fallback = build_preview(text, url)
        self.assertEqual(fallback.extractor_version, "job-card-v1")
        preview = build_preview(
            text, url, display={"role": "Программист игрового AI", "company": "1С Гейм Студиос"}
        )
        self.assertEqual(preview.extractor_version, "job-card-v2")
        for value in (preview.role, preview.company):
            self.assertEqual(text[value.start : value.end], value.value)
        self.assertEqual(preview.company.value, "1С Гейм Студиос")
        # A quote missing from this exact text cannot replace the template result.
        stale = build_preview(text, url, display={"role": "Other Role", "company": None})
        self.assertEqual(stale.extractor_version, "job-card-v1")
        self.assertEqual(stale.role, fallback.role)
