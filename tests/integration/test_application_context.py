"""Exact matcher input manifests survive cache updates and event reordering."""

from datetime import timedelta

from job_watcher.contracts.applications import source_content_reference
from job_watcher.contracts.events import decode_event
from job_watcher.contracts.semantic import ApiVacancyContentV2
from tests.integration import test_semantic as semantic_support
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings
from tests.unit.test_semantic import answer


NOW = semantic_support.NOW


class ApplicationContextTests(ServiceCase):
    def test_matching_priority_tracks_sparse_flush_and_active_lease(self):
        from job_watcher.matcher.semantic_repository import (
            matcher_ready,
            claim_batch,
            complete_batch,
        )

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            self.assertFalse(matcher_ready(conn, self.config, NOW))
            self.assertTrue(matcher_ready(conn, self.config, NOW + timedelta(seconds=600)))
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            self.assertTrue(matcher_ready(conn, self.config, NOW + timedelta(seconds=601)))
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {"input_tokens": 20, "output_tokens": 10},
                NOW + timedelta(seconds=602),
            )
            self.assertFalse(matcher_ready(conn, self.config, NOW + timedelta(seconds=603)))

    def setUp(self):
        super().setUp()
        self.config = make_live_settings(
            self, "matcher", scored_monitoring=True, codex={"enabled": True}
        ).config

    def seed(self, conn, **kwargs):
        return semantic_support.SemanticDatabaseTests.seed(self, conn, **kwargs)

    def test_completed_evaluation_publishes_exact_description_context(self):
        from job_watcher.matcher.semantic_repository import (
            claim_batch,
            complete_batch,
            accept_content,
        )

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            url = "https://hirify.me/jobs/1-systems-engineer"
            accept_content(
                conn,
                ApiVacancyContentV2(
                    application_url=url,
                    text="Build C++ systems remotely.",
                    original_url="https://jobs.example.org/1",
                    fetched_at=NOW,
                ),
                self.config.profiles,
                self.config.codex,
                NOW,
            )
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {"input_tokens": 100},
                NOW + timedelta(seconds=601),
            )
            body = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.application-context.ready'"
            ).fetchone()[0]
            context = decode_event(bytes(body), "vacancy.application-context.ready").payload
            self.assertEqual(
                context.content, source_content_reference("Build C++ systems remotely.", url)
            )
            self.assertEqual(context.original_url, "https://jobs.example.org/1")
            self.assertEqual(
                context.vacancy_version,
                conn.execute("SELECT max(vacancy_version) FROM live_evaluations").fetchone()[0],
            )

    def test_out_of_order_content_is_retained_without_replacing_current_context(self):
        from job_watcher.matcher.semantic_repository import accept_content

        with self.role_connection("matcher") as conn:
            self.seed(conn, text="New description")
            accept_content(
                conn,
                ApiVacancyContentV2(
                    application_url="https://hirify.me/jobs/1-systems-engineer",
                    text="Older description",
                    fetched_at=NOW - timedelta(seconds=10),
                ),
                self.config.profiles,
                self.config.codex,
                NOW,
            )
            self.assertEqual(
                conn.execute("SELECT text_body FROM api_vacancy_content").fetchone()[0],
                "New description",
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM application_source_versions").fetchone()[0], 2
            )

    def test_context_backfill_does_not_emit_new_evaluation_or_notification(self):
        from job_watcher.matcher.application_context import backfill_application_contexts
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {"input_tokens": 100},
                NOW + timedelta(seconds=601),
            )
            before = conn.execute(
                "SELECT count(*) FROM outbox WHERE routing_key='vacancy.evaluated'"
            ).fetchone()[0]
            result = backfill_application_contexts(conn, 100, None, NOW + timedelta(seconds=602))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.evaluated'"
                ).fetchone()[0],
                before,
            )
            self.assertGreaterEqual(result["examined"], 1)
