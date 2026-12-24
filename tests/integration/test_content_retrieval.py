from datetime import UTC, datetime, timedelta
import json

from job_watcher.contracts.live import PublicationV2
from tests.integration.support import ServiceCase
from tests.live_helpers import live_publication_data

NOW = datetime(2026, 11, 3, 8, tzinfo=UTC)


class ContentRetrievalDatabaseTests(ServiceCase):
    def test_new_revision_of_same_post_replaces_obsolete_richer_text(self):
        from job_watcher.contracts.content import PublicationReference, VacancyContent
        from job_watcher.matcher.content_repository import record_content, load_content

        with self.role_connection("matcher") as conn:
            p, _ = self.publication(conn, application_url=None)
            key = "telegram:allowed:101"
            old = VacancyContent(
                origin="telegram_post",
                key=key,
                text="Old detailed C++ role",
                fetched_at=NOW,
                source=PublicationReference.of(p),
            )
            record_content(conn, old, NOW)
            revised, _ = self.publication(
                conn, source_revision=2, text="Job changed", application_url=None
            )
            new = VacancyContent(
                origin="telegram_post",
                key=key,
                text="Updated short role",
                fetched_at=NOW + timedelta(seconds=1),
                source=PublicationReference.of(revised),
                quality="fragment",
            )
            self.assertTrue(record_content(conn, new, NOW + timedelta(seconds=1)))
            self.assertFalse(
                record_content(
                    conn,
                    old.model_copy(update={"fetched_at": NOW + timedelta(seconds=2)}),
                    NOW + timedelta(seconds=2),
                )
            )
            self.assertEqual(load_content(conn, key, allow_general=True)[0], "Updated short role")

    def test_general_source_can_pin_an_exact_job_context_without_faking_hirify(self):
        from job_watcher.contracts.content import PublicationReference, VacancyContent
        from job_watcher.matcher.content_repository import record_content
        from job_watcher.matcher.content_jobs import enqueue_description
        from tests.live_helpers import make_live_settings

        config = make_live_settings(self, "matcher", codex={"enabled": True}).config
        with self.role_connection("matcher") as conn:
            p, ident = self.publication(conn, application_url=None)
            key = "telegram:allowed:101"
            record_content(
                conn,
                VacancyContent(
                    origin="telegram_post",
                    key=key,
                    text="C++ job description",
                    fetched_at=NOW,
                    source=PublicationReference.of(p),
                ),
                NOW,
            )
            job, _ = enqueue_description(
                conn,
                ident,
                key,
                config.profiles,
                config.codex,
                NOW,
                notify=False,
                force=False,
                refresh_policy=False,
                allow_general=True,
            )
            row = conn.execute(
                "SELECT canonical_url,content_metadata FROM codex_job_context WHERE job_id=%s",
                (job,),
            ).fetchone()
            self.assertEqual(row[0], key)
            self.assertEqual(row[1]["origin"], "telegram_post")

    def test_general_context_uses_a_new_wire_version_and_partial_fallback_has_none(self):
        from types import SimpleNamespace
        from job_watcher.contracts.content import PublicationReference, VacancyContent
        from job_watcher.contracts.events import decode_event
        from job_watcher.matcher.application_context import publish_application_context

        with self.role_connection("matcher") as conn:
            p, ident = self.publication(conn, application_url=None)
            content = VacancyContent(
                origin="telegram_post",
                key="telegram:allowed:101",
                text="C++ job",
                fetched_at=NOW,
                source=PublicationReference.of(p),
            )
            metadata = dict(
                canonical_url=content.key,
                fetched_at=NOW,
                content_metadata=content.model_dump(mode="json", exclude={"text"}),
            )
            context = publish_application_context(
                conn,
                SimpleNamespace(vacancy_id=ident, vacancy_version=1),
                content.text,
                metadata,
                NOW,
            )
            self.assertEqual(context.content.origin, "telegram_post")
            route, body = conn.execute(
                "SELECT routing_key,body FROM outbox WHERE routing_key='vacancy.application-context.ready'"
            ).fetchone()
            self.assertEqual(decode_event(bytes(body), route).schema_version, 2)
            metadata["content_metadata"]["quality"] = "post_fallback"
            self.assertIsNone(
                publish_application_context(
                    conn,
                    SimpleNamespace(vacancy_id=ident, vacancy_version=2),
                    content.text,
                    metadata,
                    NOW,
                )
            )

    def publication(self, conn, **changes):
        from job_watcher.matcher.repository import observe

        p = PublicationV2.model_validate_json(json.dumps(live_publication_data(**changes)))
        vacancy_id, _, _ = observe(conn, p)
        return p, vacancy_id

    def test_requests_are_idempotent_by_exact_publication_and_canonical_link(self):
        from job_watcher.matcher.content_repository import request_description

        with self.role_connection("matcher") as conn:
            p, ident = self.publication(conn)
            one = request_description(
                conn, p, ident, "https://careers.example.test/jobs/42?utm_source=tg", NOW
            )
            two = request_description(conn, p, ident, "https://careers.example.test/jobs/42", NOW)
            self.assertEqual(one, two)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM description_requests").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.description.requested'"
                ).fetchone()[0],
                1,
            )

    def test_full_original_description_is_not_replaced_by_later_digest_fallback(self):
        from job_watcher.contracts.content import PublicationReference, VacancyContent
        from job_watcher.matcher.content_repository import record_content, load_content

        url = "https://careers.example.test/jobs/42"
        with self.role_connection("matcher") as conn:
            p, _ = self.publication(conn)
            record_content(
                conn,
                VacancyContent(
                    origin="original_page",
                    key=url,
                    text="Full C++ requirements and terms.",
                    fetched_at=NOW,
                ),
                NOW,
            )
            record_content(
                conn,
                VacancyContent(
                    origin="telegram_post",
                    key=url,
                    text="Digest: C++ vacancy",
                    fetched_at=NOW + timedelta(minutes=1),
                    source=PublicationReference.of(p),
                    quality="post_fallback",
                ),
                NOW + timedelta(minutes=1),
            )
            row = load_content(conn, url, allow_general=True)
            self.assertEqual(row[0], "Full C++ requirements and terms.")
            self.assertEqual(row[2]["origin"], "original_page")

    def test_current_result_is_durable_and_duplicate_completion_is_harmless(self):
        from job_watcher.contracts.content import (
            DescriptionResult,
            PublicationReference,
            VacancyContent,
        )
        from job_watcher.matcher.content_repository import (
            request_description,
            accept_description_result,
            load_content,
        )

        url = "https://careers.example.test/jobs/42"
        with self.role_connection("matcher") as conn:
            p, ident = self.publication(conn)
            request = request_description(conn, p, ident, url, NOW)
            result = DescriptionResult(
                request_id=request,
                publication=PublicationReference.of(p),
                target_url=url,
                outcome="fetched",
                content=VacancyContent(
                    origin="original_page", key=url, text="C++ job description", fetched_at=NOW
                ),
            )
            self.assertTrue(accept_description_result(conn, result, NOW))
            self.assertFalse(accept_description_result(conn, result, NOW))
            self.assertEqual(load_content(conn, url, allow_general=True)[0], "C++ job description")
            self.assertEqual(
                conn.execute("SELECT state FROM description_requests").fetchone()[0], "fetched"
            )

    def test_old_result_cannot_install_content_after_a_parent_revision_changed(self):
        from job_watcher.contracts.content import (
            DescriptionResult,
            PublicationReference,
            VacancyContent,
        )
        from job_watcher.matcher.content_repository import (
            request_description,
            accept_description_result,
            load_content,
        )

        with self.role_connection("matcher") as conn:
            p, ident = self.publication(conn)
            request = request_description(conn, p, ident, p.application_url, NOW)
            self.publication(conn, source_revision=2, text="The vacancy was changed")
            result = DescriptionResult(
                request_id=request,
                publication=PublicationReference.of(p),
                target_url=p.application_url,
                outcome="fetched",
                content=VacancyContent(
                    origin="original_page",
                    key=p.application_url,
                    text="Obsolete C++ role",
                    fetched_at=NOW,
                ),
            )
            self.assertFalse(accept_description_result(conn, result, NOW))
            self.assertIsNone(load_content(conn, p.application_url, allow_general=True))
            self.assertEqual(
                conn.execute("SELECT state FROM description_requests").fetchone()[0], "superseded"
            )

    def test_failed_fetch_has_a_descriptive_durable_outcome_and_no_fake_description(self):
        from job_watcher.contracts.content import DescriptionResult, PublicationReference
        from job_watcher.matcher.content_repository import (
            request_description,
            accept_description_result,
            load_content,
        )

        with self.role_connection("matcher") as conn:
            p, ident = self.publication(conn)
            request = request_description(conn, p, ident, p.application_url, NOW)
            result = DescriptionResult(
                request_id=request,
                publication=PublicationReference.of(p),
                target_url=p.application_url,
                outcome="failed",
                error_code="access_denied",
                http_status=403,
                message="The job website denied access; the source post is preserved.",
            )
            self.assertTrue(accept_description_result(conn, result, NOW))
            self.assertIsNone(load_content(conn, p.application_url, allow_general=True))
            value = conn.execute("SELECT result FROM description_requests").fetchone()[0]
            self.assertEqual(value["http_status"], 403)
            self.assertIn("source post", value["message"])

    def test_old_hirify_cache_remains_available_with_content_mode_off(self):
        from job_watcher.matcher.content_repository import load_content

        with self.role_connection("matcher") as conn:
            conn.execute(
                "INSERT INTO api_vacancy_content VALUES(%s,%s,%s)",
                ("https://hirify.me/jobs/123", "Legacy description", NOW),
            )
            row = load_content(conn, "https://hirify.me/jobs/123")
            self.assertEqual(row[:2], ("Legacy description", NOW))
            self.assertEqual(row[2]["origin"], "hirify_api")

    def test_cached_body_can_be_replicated_with_distinct_current_provenance(self):
        from job_watcher.contracts.content import PublicationReference, VacancyContent
        from job_watcher.matcher.opportunities import publish_content

        with self.role_connection("matcher") as conn:
            p, _ = self.publication(conn)
            one = VacancyContent(
                origin="original_page",
                key=p.application_url,
                text="Same exact description",
                fetched_at=NOW,
                source=PublicationReference.of(p),
            )
            publish_content(conn, one, NOW)
            second, _ = self.publication(conn, external_id="102")
            two = one.model_copy(update={"source": PublicationReference.of(second)})
            publish_content(conn, two, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.content.ready'"
                ).fetchone()[0],
                2,
            )

    def test_complete_redirect_content_wins_over_previous_fallback_at_requested_url(self):
        from job_watcher.contracts.content import PublicationReference, VacancyContent
        from job_watcher.matcher.content_repository import record_content, load_content

        with self.role_connection("matcher") as conn:
            p, _ = self.publication(conn)
            record_content(
                conn,
                VacancyContent(
                    origin="telegram_post",
                    key=p.application_url,
                    text="Short fallback",
                    quality="post_fallback",
                    source=PublicationReference.of(p),
                    fetched_at=NOW,
                ),
                NOW,
            )
            final = "https://employer.example.test/job/42"
            record_content(
                conn,
                VacancyContent(
                    origin="original_page",
                    key=final,
                    text="Full canonical description",
                    fetched_at=NOW,
                ),
                NOW,
            )
            conn.execute(
                "INSERT INTO content_url_aliases VALUES(%s,%s,%s)", (p.application_url, final, NOW)
            )
            self.assertEqual(
                load_content(conn, p.application_url, allow_general=True)[0],
                "Full canonical description",
            )

    def test_hirify_slug_alias_reuses_numeric_id_cache_before_another_http_request(self):
        from job_watcher.matcher.content_repository import load_content

        with self.role_connection("matcher") as conn:
            conn.execute(
                "INSERT INTO api_vacancy_content VALUES(%s,%s,%s)",
                ("https://hirify.me/jobs/123-new-title", "Existing API description", NOW),
            )
            self.assertEqual(
                load_content(conn, "https://hirify.me/jobs/123-old-title", allow_general=True).text,
                "Existing API description",
            )
            self.assertIsNone(
                load_content(conn, "https://hirify.me/jobs/12-old-title", allow_general=True)
            )
            self.assertIsNone(load_content(conn, "https://hirify.me/jobs/123-old-title"))
