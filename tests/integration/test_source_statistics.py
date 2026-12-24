from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelopeV2
from job_watcher.contracts.live import PublicationV2
from job_watcher.contracts.semantic import ApiVacancyContent
from job_watcher.matcher.live_processor import LiveMatcherProcessor
from tests.integration.support import ServiceCase
from tests.live_helpers import live_publication_data, make_live_settings

NOW = datetime(2026, 11, 2, 6, tzinfo=UTC)


class SourceStatisticsDatabaseTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.config = make_live_settings(
            self,
            "matcher",
            codex={"enabled": True},
            match_thresholds={"soft": "0.55", "hard": "0.82"},
        ).config

    def publish(self, conn, source, number, *, text="C++ engineer", url=None, revision=1):
        pub = PublicationV2.model_validate_json(
            json.dumps(
                live_publication_data(
                    source_id=source,
                    external_id=str(number),
                    source_revision=revision,
                    text=text,
                    application_url=url,
                )
            )
        )
        LiveMatcherProcessor(
            self.config.profiles, codex=self.config.codex, admission=self.config.admission
        ).handle(
            conn,
            EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=pub,
            ),
        )
        conn.execute(
            "UPDATE monitor_publications SET received_at=%s WHERE source_id=%s AND external_id=%s",
            (NOW, source, str(number)),
        )

    def test_waiting_content_is_unranked_and_not_penalized_as_useless(self):
        from job_watcher.matcher.source_statistics import source_statistics

        with self.role_connection("matcher") as conn:
            self.publish(conn, "awaiting", 1)
            value = source_statistics(conn, self.config, NOW + timedelta(seconds=1))["sources"][0]
            self.assertEqual(value["received"], 1)
            self.assertEqual(value["waiting_content"], 1)
            self.assertIsNone(value["useful_yield"])
            self.assertEqual(value["rank_state"], "insufficient_sample")
            self.assertIsNone(value["estimated_tokens"])

    def test_edits_and_retries_count_once_and_window_excludes_old_publications(self):
        from job_watcher.matcher.source_statistics import source_statistics

        with self.role_connection("matcher") as conn:
            self.publish(conn, "noise", 1, text="")
            self.publish(conn, "noise", 1, text=" ", revision=2)
            self.publish(conn, "noise", 2, text="")
            conn.execute(
                "UPDATE monitor_publications SET received_at=%s WHERE external_id='2'",
                (NOW - timedelta(days=31),),
            )
            value = source_statistics(
                conn, self.config, NOW + timedelta(seconds=1), minimum_sample=1
            )["sources"][0]
            self.assertEqual(value["received"], 1)
            self.assertEqual(value["locally_filtered"], 1)
            self.assertEqual(value["useful_yield"], 0)
            self.assertEqual(value["rank_state"], "ranked")

    def test_shared_batch_attribution_reconciles_and_source_edits_do_not_rewrite_cost(self):
        from job_watcher.matcher.source_statistics import source_statistics
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )
        from tests.unit.test_semantic import answer

        with self.role_connection("matcher") as conn:
            for number in (1, 2):
                url = f"https://hirify.me/jobs/{number}-systems"
                self.publish(conn, "a", number, url=url)
                if number == 1:
                    self.publish(conn, "b", number, url=url)
                accept_content(
                    conn,
                    ApiVacancyContent(
                        application_url=url,
                        text=f"Build C++ systems remotely. Posting {number}",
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
                {"items": [answer(x["id"]) for x in batch["items"]]},
                {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 40},
                NOW + timedelta(seconds=601),
            )
            stats = source_statistics(
                conn, self.config, NOW + timedelta(seconds=602), minimum_sample=1
            )
            sources = {s["source_id"]: s for s in stats["sources"]}
            self.assertEqual(sources["a"]["useful"], 2)
            self.assertEqual(sources["b"]["useful"], 1)
            self.assertAlmostEqual(sources["a"]["estimated_tokens"], 105)
            self.assertAlmostEqual(sources["b"]["estimated_tokens"], 35)
            self.assertEqual(sum(s["estimated_tokens"] for s in sources.values()), 140)
            self.publish(conn, "b", 1, text="", revision=2)
            self.assertEqual(
                source_statistics(conn, self.config, NOW + timedelta(seconds=603))[
                    "matching_usage"
                ]["attributed_tokens"],
                140,
            )

    def test_stale_worker_usage_is_recorded_without_accepting_stale_results(self):
        from job_watcher.matcher.source_statistics import source_statistics
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )

        url = "https://hirify.me/jobs/3-stale"
        with self.role_connection("matcher") as conn:
            self.publish(conn, "source", 3, url=url)
            accept_content(
                conn,
                ApiVacancyContent(application_url=url, text="C++", fetched_at=NOW),
                self.config.profiles,
                self.config.codex,
                NOW,
            )
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            self.publish(conn, "source", 3, text="", revision=2)
            result = complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": []},
                {"input_tokens": 100, "output_tokens": 10},
                NOW + timedelta(seconds=601),
            )
            self.assertEqual(result["completed"], 0)
            self.assertEqual(
                source_statistics(conn, self.config, NOW + timedelta(seconds=602))[
                    "matching_usage"
                ]["attributed_tokens"],
                110,
            )

    def test_statistics_service_query_uses_own_schema_and_rejects_unknown_fields(self):
        from job_watcher.assistant.project_query import service_query

        settings = self.settings("matcher").model_copy(update={"config": self.config})
        with self.role_connection("matcher") as conn:
            result = service_query(conn, settings, {"operation": "source_statistics"}, NOW)
            self.assertIn("sources", result)
            rejected = service_query(
                conn,
                settings,
                {"operation": "source_statistics", "arguments": {"source": "; false"}},
                NOW,
            )
            self.assertIn("action_error", rejected)

    def test_in_flight_and_missing_usage_are_unknown_rather_than_free(self):
        from job_watcher.matcher.source_statistics import source_statistics
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )
        from tests.unit.test_semantic import answer

        url = "https://hirify.me/jobs/40-usage"
        with self.role_connection("matcher") as conn:
            self.publish(conn, "source", 1, url=url)
            accept_content(
                conn,
                ApiVacancyContent(application_url=url, text="C++", fetched_at=NOW),
                self.config.profiles,
                self.config.codex,
                NOW,
            )
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            before = source_statistics(conn, self.config, NOW + timedelta(seconds=601))
            self.assertIsNone(before["sources"][0]["estimated_tokens"])
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                NOW + timedelta(seconds=602),
            )
            after = source_statistics(conn, self.config, NOW + timedelta(seconds=603))
            self.assertIsNone(after["sources"][0]["estimated_tokens"])
            self.assertTrue(after["sources"][0]["usage"]["incomplete"])
            self.assertIsNone(after["matching_usage"]["actual_tokens"])

    def test_feedback_completions_preserve_known_usage_in_the_shared_budget(self):
        from job_watcher.matcher.feedback_learning import complete_interpretation

        token = uuid4()
        with self.role_connection("matcher") as conn:
            conn.execute(
                "INSERT INTO codex_batches(token,started_at,item_count,reserved_tokens,purpose) "
                "VALUES(%s,%s,1,5000,'feedback')",
                (token, NOW),
            )
            complete_interpretation(
                conn, self.config, token, None, {"input_tokens": 10, "output_tokens": 1}, NOW
            )
            self.assertTrue(
                conn.execute(
                    "SELECT usage_known FROM codex_batches WHERE token=%s", (token,)
                ).fetchone()[0]
            )

    def test_cached_screening_reversion_uses_current_bound_job_not_newest_created(self):
        from job_watcher.matcher.source_statistics import source_statistics
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )
        from tests.unit.test_semantic import answer

        url = "https://hirify.me/jobs/41-revert"
        with self.role_connection("matcher") as conn:
            self.publish(conn, "source", 1, url=url)
            for n, text in enumerate(["C++ community notice", "C++ real vacancy"]):
                when = NOW + timedelta(seconds=2000 * n)
                accept_content(
                    conn,
                    ApiVacancyContent(application_url=url, text=text, fetched_at=when),
                    self.config.profiles,
                    self.config.codex,
                    when,
                )
                batch = claim_batch(conn, self.config, when + timedelta(seconds=600))
                response = (
                    answer(batch["items"][0]["id"])
                    if n
                    else {
                        "id": batch["items"][0]["id"],
                        "kind": "screened_out",
                        "reason": "not_a_vacancy",
                        "evidence": text,
                        "profile_ids": [p.id for p in self.config.profiles],
                    }
                )
                complete_batch(
                    conn,
                    self.config,
                    batch["token"],
                    {"items": [response]},
                    {},
                    when + timedelta(seconds=601),
                )
            accept_content(
                conn,
                ApiVacancyContent(
                    application_url=url,
                    text="C++ community notice",
                    fetched_at=NOW + timedelta(seconds=4000),
                ),
                self.config.profiles,
                self.config.codex,
                NOW + timedelta(seconds=4000),
            )
            value = source_statistics(conn, self.config, NOW + timedelta(seconds=4001))["sources"][
                0
            ]
            self.assertEqual(value["screened_out"], 1)
            self.assertEqual(value["useful"], 0)
