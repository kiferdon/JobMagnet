from datetime import UTC, datetime
from hashlib import sha256
import unittest
from uuid import uuid4

NOW = datetime(2026, 11, 3, 8, tzinfo=UTC)


def reference(**changes):
    from job_watcher.contracts.content import PublicationReference

    return PublicationReference(
        source_id="allowed", external_id="101", source_revision=1, content_hash="a" * 64, **changes
    )


class ContentContractTests(unittest.TestCase):
    def test_original_content_key_is_the_shared_canonical_identity(self):
        from job_watcher.contracts.content import VacancyContent

        c = VacancyContent(
            origin="original_page",
            key="https://example.test/job/42?utm_source=tg",
            text="C++",
            fetched_at=NOW,
        )
        self.assertEqual(c.key, "https://example.test/job/42")

    def test_telegram_origin_has_explicit_source_and_exact_hash(self):
        from job_watcher.contracts.content import VacancyContent

        c = VacancyContent(
            origin="telegram_post",
            key="telegram:allowed:101",
            text="C++ job",
            fetched_at=NOW,
            source=reference(),
        )
        self.assertEqual(c.content_sha256, sha256(b"C++ job").hexdigest())
        self.assertEqual(c.application_url, c.key)
        for changes in [
            {"source": None},
            {"key": "telegram:other:101"},
            {"content_sha256": "b" * 64},
        ]:
            raw = c.model_dump(mode="json")
            raw.update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                VacancyContent.model_validate(raw)

    def test_original_page_requires_public_non_telegram_url_and_complete_content(self):
        from job_watcher.contracts.content import VacancyContent

        for key in [
            "https://jobs.example.test/job/42",
            "https://www.linkedin.com/jobs/view/123456",
        ]:
            self.assertEqual(
                VacancyContent(origin="original_page", key=key, text="C++ job", fetched_at=NOW).key,
                key,
            )
        for key in ["https://t.me/example/42", "telegram:allowed:101", "https://127.0.0.1/job/1"]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                VacancyContent(origin="original_page", key=key, text="C++ job", fetched_at=NOW)

    def test_new_content_and_request_result_routes_roundtrip_without_relaxing_hirify(self):
        from job_watcher.contracts.content import (
            DescriptionRequest,
            DescriptionResult,
            VacancyContent,
        )
        from job_watcher.contracts.events import (
            EventEnvelope,
            EventEnvelopeV3,
            decode_event,
            encode_event,
        )
        from job_watcher.contracts.semantic import ApiVacancyContent

        with self.assertRaises(ValueError):
            ApiVacancyContent(
                application_url="https://example.test/job/42", text="job", fetched_at=NOW
            )
        request = DescriptionRequest(
            request_id=uuid4(), publication=reference(), target_url="https://example.test/job/42"
        )
        content = VacancyContent(
            origin="original_page", key=request.target_url, text="C++ job", fetched_at=NOW
        )
        result = DescriptionResult(
            request_id=request.request_id,
            publication=request.publication,
            target_url=request.target_url,
            outcome="fetched",
            content=content,
        )
        for route, payload, version in [
            ("vacancy.description.requested", request, 1),
            ("vacancy.description.resolved", result, 1),
            ("vacancy.content.ready", content, 3),
        ]:
            model = EventEnvelope if version == 1 else EventEnvelopeV3
            event = model(
                event_id=uuid4(),
                schema_version=version,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=payload,
            )
            self.assertEqual(decode_event(encode_event(event), route).payload, payload)

    def test_failed_result_is_explained_and_cannot_claim_success_without_content(self):
        from job_watcher.contracts.content import DescriptionResult

        raw = dict(
            request_id=uuid4(), publication=reference(), target_url="https://example.test/job/42"
        )
        with self.assertRaises(ValueError):
            DescriptionResult(**raw, outcome="fetched")
        with self.assertRaises(ValueError):
            DescriptionResult(**raw, outcome="failed")
        self.assertEqual(
            DescriptionResult(
                **raw,
                outcome="failed",
                error_code="access_denied",
                message="The website denied access.",
            ).error_code,
            "access_denied",
        )

    def test_general_application_reference_is_a_new_wire_type(self):
        from job_watcher.contracts.applications import ContentReference, ContentReferenceV2

        with self.assertRaises(ValueError):
            ContentReference(
                origin="telegram_post", canonical_url="telegram:allowed:101", sha256="a" * 64
            )
        ref = ContentReferenceV2(
            origin="telegram_post",
            canonical_url="telegram:allowed:101",
            sha256="a" * 64,
            source=reference(),
        )
        self.assertEqual(ref.source.source_revision, 1)

    def test_partial_content_cannot_be_an_authoritative_application_context(self):
        from job_watcher.contracts.applications import ApplicationContextV2

        for quality in ["post_fallback", "fragment"]:
            with self.subTest(quality=quality), self.assertRaises(ValueError):
                ApplicationContextV2(
                    vacancy_id=uuid4(),
                    vacancy_version=1,
                    fetched_at=NOW,
                    content=dict(
                        origin="telegram_post",
                        canonical_url="telegram:allowed:101",
                        sha256="a" * 64,
                        source=reference(),
                        quality=quality,
                    ),
                )


if __name__ == "__main__":
    unittest.main()


class DiscoveryV2ContractTests(unittest.TestCase):
    def snapshot(self):
        from job_watcher.contracts.content import LinkDiscoverySnapshot

        return LinkDiscoverySnapshot(
            post_url="https://www.linkedin.com/feed/update/urn:li:activity:123",
            final_url="https://www.linkedin.com/feed/update/urn:li:activity:123",
            post_key="urn:li:activity:123",
            author_key="https://www.linkedin.com/in/owner",
            observed_at=NOW,
            document_sha256="a" * 64,
            links=[],
            complete=True,
        )

    def test_v2_empty_discovery_roundtrip_and_v1_routes_unchanged(self):
        from job_watcher.contracts.content import DescriptionRequestV2, DescriptionResultV2
        from job_watcher.contracts.events import EventEnvelopeV2, decode_event, encode_event

        request = DescriptionRequestV2(
            request_id=uuid4(),
            publication=reference(),
            target_url=self.snapshot().post_url,
            retrieval_generation=1,
            extraction_version="linkedin-discovery-v1",
        )
        result = DescriptionResultV2(
            **request.model_dump(exclude={"notify", "parent", "force"}),
            outcome="discovery",
            discovery=self.snapshot(),
        )
        for route, value in [
            ("vacancy.description.requested", request),
            ("vacancy.description.resolved", result),
        ]:
            event = EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=value,
            )
            self.assertEqual(decode_event(encode_event(event), route).payload, value)
            with self.assertRaises(ValueError):
                decode_event(encode_event(event), "custom.description.requested")

    def test_discovery_rejects_private_urls_comment_missing_identity_and_false_hash(self):
        from job_watcher.contracts.content import DiscoveredJobLink, LinkDiscoverySnapshot

        base = dict(
            raw_href="https://careers.example.test/job/1",
            candidate_url="https://careers.example.test/job/1",
            origin="author_comment",
            revision_sha256="b" * 64,
            author_key="https://www.linkedin.com/in/owner",
        )
        with self.assertRaises(ValueError):
            DiscoveredJobLink(**base)
        for changes in [
            {"final_url": "http://127.0.0.1/"},
            {"evidence_sha256": "c" * 64},
            {"author_key": None, "links": [dict(base, comment_id="1")]},
        ]:
            raw = self.snapshot().model_dump(mode="json")
            raw.update(changes)
            with self.assertRaises(ValueError):
                LinkDiscoverySnapshot.model_validate_json(__import__("json").dumps(raw))


class DiscoveryCacheCompatibilityTests(unittest.TestCase):
    def test_v2_content_cache_can_rebind_to_custom_v1_without_wire_extensions(self):
        from job_watcher.contracts.content import (
            DescriptionResultV2,
            CustomDescriptionRequest,
            VacancyContent,
        )
        from job_watcher.web_reader.original_processor import CustomOriginalProcessor
        from job_watcher.config_content import ContentSettings

        url = "https://careers.example.test/job/42"
        source = DescriptionResultV2(
            request_id=uuid4(),
            publication=reference(),
            target_url=url,
            retrieval_generation=2,
            extraction_version="discovery-v1",
            outcome="fetched",
            content=VacancyContent(
                origin="original_page", key=url, text="C++ role", fetched_at=NOW
            ),
        )
        request = CustomDescriptionRequest(request_id=uuid4(), owner_id="owner", target_url=url)
        cached = CustomOriginalProcessor(ContentSettings())._cached(
            request, source.model_dump(mode="json")
        )
        self.assertEqual(cached.request_id, request.request_id)
        self.assertEqual(cached.owner_id, "owner")
        self.assertEqual(cached.outcome, "cached")
        self.assertIsNone(cached.content.source)
