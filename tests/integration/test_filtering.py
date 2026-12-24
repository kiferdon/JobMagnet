from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelopeV2, decode_event
from job_watcher.contracts.live import PublicationV2
from job_watcher.matcher.live_processor import LiveMatcherProcessor
from tests.integration.support import ServiceCase
from tests.live_helpers import live_publication_data, make_live_settings

NOW = datetime(2026, 11, 2, 6, tzinfo=UTC)


class FilteringDatabaseTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.config = make_live_settings(self, "matcher", codex={"enabled": True}).config

    def publish(self, conn, **changes):
        publication = PublicationV2.model_validate_json(
            json.dumps(live_publication_data(**changes))
        )
        event = EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            occurred_at=NOW,
            correlation_id=uuid4(),
            payload=publication,
        )
        processor = LiveMatcherProcessor(
            self.config.profiles, codex=self.config.codex, admission=self.config.admission
        )
        processor.handle(conn, event)
        return publication

    def test_empty_publication_is_durable_but_never_queues_ai(self):
        with self.role_connection("matcher") as conn:
            self.publish(conn, text="", application_url=None)
            self.assertEqual(conn.execute("SELECT count(*) FROM observations").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_jobs").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT state FROM publication_admission").fetchone()[0],
                "locally_filtered",
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 0)

    def test_edit_from_empty_to_valid_reopens_work_without_resetting_identity(self):
        with self.role_connection("matcher") as conn:
            self.publish(conn, text="", application_url=None)
            self.publish(
                conn, text="Unreal engineer wanted", application_url=None, source_revision=2
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT state FROM codex_jobs").fetchone()[0], "waiting_content"
            )
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM publication_admission WHERE source_revision=2"
                ).fetchone()[0],
                "admitted",
            )

    def test_skipped_source_cannot_suppress_shared_admitted_source(self):
        with self.role_connection("matcher") as conn:
            self.publish(conn, source_id="one", text="Engine programmer")
            self.publish(conn, source_id="two", text="Systems programmer")
            self.publish(conn, source_id="one", text="", application_url=None, source_revision=2)
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT state FROM codex_jobs").fetchone()[0], "waiting_content"
            )

    def test_exact_revision_override_and_replay_are_idempotent(self):
        from job_watcher.matcher.admission_repository import reprocess_publication

        with self.role_connection("matcher") as conn:
            publication = self.publish(conn, text="", application_url=None)
            for _ in range(2):
                reprocess_publication(
                    conn, self.config, publication.source_id, publication.external_id, 1, NOW
                )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM admission_overrides").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT state FROM publication_admission").fetchone()[0], "admitted"
            )
            self.publish(conn, text=" ", application_url=None, source_revision=2)
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM publication_admission WHERE source_revision=2"
                ).fetchone()[0],
                "locally_filtered",
            )
            with self.assertRaises(ValueError):
                reprocess_publication(
                    conn, self.config, publication.source_id, publication.external_id, 1, NOW
                )

    def test_skip_decision_event_is_versioned_and_feed_has_explicit_state(self):
        from job_watcher.matcher.feed import list_feed

        with self.role_connection("matcher") as conn:
            self.publish(conn, text="", application_url=None)
            body = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.processing.changed'"
            )
            event = decode_event(bytes(body.fetchone()[0]), "vacancy.processing.changed")
            self.assertEqual(event.payload.state, "locally_filtered")
            page = list_feed(conn, config=self.config)
            self.assertEqual(page["items"][0]["state"], "locally_filtered")

    def test_all_sources_skipped_fences_old_ai_worker(self):
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )
        from tests.unit.test_semantic import answer

        url = "https://hirify.me/jobs/12-engine"
        with self.role_connection("matcher") as conn:
            self.publish(conn, application_url=url)
            accept_content(
                conn,
                ApiVacancyContent(application_url=url, text="C++ engine", fetched_at=NOW),
                self.config.profiles,
                self.config.codex,
                NOW,
            )
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            self.assertIsNotNone(batch)
            self.publish(conn, text="", application_url=None, source_revision=2)
            result = complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                NOW + timedelta(seconds=601),
            )
            self.assertEqual(result["completed"], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 0)

    def test_compact_screening_completes_without_fake_evaluation_and_reuses_cache(self):
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )

        url = "https://hirify.me/jobs/13-notice"
        with self.role_connection("matcher") as conn:
            self.publish(conn, application_url=url)
            accept_content(
                conn,
                ApiVacancyContent(
                    application_url=url, text="Administrative notice", fetched_at=NOW
                ),
                self.config.profiles,
                self.config.codex,
                NOW,
            )
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            raw = {
                "id": batch["items"][0]["id"],
                "kind": "screened_out",
                "reason": "not_a_vacancy",
                "evidence": "Administrative notice",
                "profile_ids": [p.id for p in self.config.profiles if p.enabled],
            }
            result = complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [raw]},
                {"input_tokens": 10},
                NOW + timedelta(seconds=601),
            )
            self.assertEqual(result["completed"], 1)
            self.assertEqual(
                conn.execute("SELECT state FROM codex_jobs WHERE state!='superseded'").fetchone()[
                    0
                ],
                "screened_out",
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 0)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.evaluated'"
                ).fetchone()[0],
                0,
            )
            self.publish(conn, source_id="second", application_url=url)
            self.assertIsNone(claim_batch(conn, self.config, NOW + timedelta(seconds=1300)))
            from job_watcher.matcher.admission_repository import reprocess_publication

            reprocess_publication(
                conn, self.config, "allowed", "101", 1, NOW + timedelta(seconds=1301)
            )
            forced = claim_batch(conn, self.config, NOW + timedelta(seconds=2000))
            self.assertIsNotNone(forced)
            self.assertTrue(forced["items"][0]["force_evaluation"])

    def test_prompt_upgrade_reuses_legacy_success_without_new_inference(self):
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
            sync_jobs,
        )
        from job_watcher.matcher.semantic import semantic_key
        from tests.unit.test_semantic import answer

        url = "https://hirify.me/jobs/14-legacy"
        text = "Build C++ systems remotely."
        with self.role_connection("matcher") as conn:
            self.publish(conn, application_url=url)
            accept_content(
                conn,
                ApiVacancyContent(application_url=url, text=text, fetched_at=NOW),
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
                {},
                NOW + timedelta(seconds=601),
            )
            legacy = semantic_key(
                text, self.config.profiles, self.config.codex, _version="semantic-v2"
            )
            conn.execute(
                "UPDATE codex_jobs SET cache_key=%s,base_cache_key=%s WHERE state='succeeded'",
                (legacy, legacy),
            )
            conn.execute("UPDATE codex_cache SET cache_key=%s", (legacy,))
            sync_jobs(conn, self.config, NOW + timedelta(seconds=602))
            self.assertIsNone(claim_batch(conn, self.config, NOW + timedelta(seconds=1300)))
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 1)

    def test_manual_reprocess_only_revives_current_content_after_two_screened_versions(self):
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )
        from job_watcher.matcher.admission_repository import reprocess_publication

        url = "https://hirify.me/jobs/30-notice"
        with self.role_connection("matcher") as conn:
            self.publish(conn, application_url=url)
            for n, text in enumerate(["Administrative notice A", "Administrative notice B"]):
                when = NOW + timedelta(seconds=2000 * n)
                accept_content(
                    conn,
                    ApiVacancyContent(application_url=url, text=text, fetched_at=when),
                    self.config.profiles,
                    self.config.codex,
                    when,
                )
                batch = claim_batch(conn, self.config, when + timedelta(seconds=600))
                raw = {
                    "id": batch["items"][0]["id"],
                    "kind": "screened_out",
                    "reason": "not_a_vacancy",
                    "evidence": text,
                    "profile_ids": [p.id for p in self.config.profiles],
                }
                complete_batch(
                    conn,
                    self.config,
                    batch["token"],
                    {"items": [raw]},
                    {},
                    when + timedelta(seconds=601),
                )
            reprocess_publication(
                conn, self.config, "allowed", "101", 1, NOW + timedelta(seconds=4000)
            )
            forced = claim_batch(conn, self.config, NOW + timedelta(seconds=4700))
            self.assertEqual([i["text"] for i in forced["items"]], ["Administrative notice B"])

    def test_conflicting_sources_get_independent_content_jobs_and_full_evaluations(self):
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )
        from tests.unit.test_semantic import answer

        a, b = "https://hirify.me/jobs/31-first", "https://hirify.me/jobs/32-second"
        with self.role_connection("matcher") as conn:
            self.publish(conn, source_id="one", application_url=a)
            self.publish(conn, source_id="two", application_url=a)
            accept_content(
                conn,
                ApiVacancyContent(application_url=a, text="C++ community notice", fetched_at=NOW),
                self.config.profiles,
                self.config.codex,
                NOW,
            )
            first = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            complete_batch(
                conn,
                self.config,
                first["token"],
                {
                    "items": [
                        {
                            "id": first["items"][0]["id"],
                            "kind": "screened_out",
                            "reason": "not_a_vacancy",
                            "evidence": "C++ community notice",
                            "profile_ids": [p.id for p in self.config.profiles],
                        }
                    ]
                },
                {},
                NOW + timedelta(seconds=601),
            )
            self.publish(conn, source_id="two", source_revision=2, application_url=b)
            accept_content(
                conn,
                ApiVacancyContent(
                    application_url=b,
                    text="C++ actual vacancy",
                    fetched_at=NOW + timedelta(seconds=700),
                ),
                self.config.profiles,
                self.config.codex,
                NOW + timedelta(seconds=700),
            )
            claim_at = max(
                NOW + timedelta(seconds=1500), datetime.now(UTC) + timedelta(seconds=601)
            )
            batch = claim_batch(conn, self.config, claim_at)
            self.assertIsNotNone(batch)
            self.assertEqual(
                {i["text"] for i in batch["items"]}, {"C++ community notice", "C++ actual vacancy"}
            )
            self.assertTrue(all(i["force_evaluation"] for i in batch["items"]))
            attributed = dict(
                conn.execute(
                    "SELECT job_id,array_agg(source_id ORDER BY source_id) FROM codex_batch_sources "
                    "WHERE token=%s GROUP BY job_id",
                    (batch["token"],),
                ).fetchall()
            )
            for item in batch["items"]:
                from uuid import UUID

                self.assertEqual(
                    attributed[UUID(item["id"])],
                    ["one"] if item["text"] == "C++ community notice" else ["two"],
                )
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(i["id"]) for i in batch["items"]]},
                {},
                claim_at + timedelta(seconds=1),
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM current_content_jobs").fetchone()[0], 2
            )
            result = conn.execute(
                "SELECT payload FROM live_evaluations ORDER BY vacancy_version DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(result["profile_results"][0]["eligibility"], "unknown")
            self.assertEqual(result["profile_results"][0]["category"], "potential")

    def test_cached_result_reactivation_publishes_new_version_after_invalidation(self):
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )
        from tests.unit.test_semantic import answer

        url = "https://hirify.me/jobs/33-restore"
        with self.role_connection("matcher") as conn:
            self.publish(conn, application_url=url)
            accept_content(
                conn,
                ApiVacancyContent(application_url=url, text="C++", fetched_at=NOW),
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
                {},
                NOW + timedelta(seconds=601),
            )
            self.publish(conn, application_url=None, text="", source_revision=2)
            self.publish(conn, application_url=url, source_revision=3)
            self.assertEqual(conn.execute("SELECT current_version FROM vacancies").fetchone()[0], 2)
