from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from job_watcher.contracts.live import PublicationV2
from job_watcher.contracts.events import EventEnvelope, EventEnvelopeV2
from job_watcher.contracts.semantic import ApiVacancyContent
from job_watcher.matcher.live_processor import LiveMatcherProcessor
from tests.integration.support import ServiceCase
from tests.live_helpers import live_publication_data, make_live_settings
from tests.unit.test_semantic import answer

NOW = datetime(2026, 10, 27, 6, tzinfo=UTC)


class SemanticDatabaseTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.config = make_live_settings(
            self, "matcher", scored_monitoring=True, codex={"enabled": True}
        ).config

    def seed(self, conn, number=1, text="Build C++ systems remotely.", notify=False):
        from job_watcher.matcher.semantic_repository import accept_content

        url = f"https://hirify.me/jobs/{number}-systems-engineer"
        pub = PublicationV2.model_validate_json(
            json.dumps(
                live_publication_data(
                    external_id=str(number), application_url=url, text="Teaser: C++"
                )
            )
        )
        event = EventEnvelopeV2(
            event_id=uuid4(), schema_version=2, occurred_at=NOW, correlation_id=uuid4(), payload=pub
        )
        LiveMatcherProcessor(self.config.profiles, scored=True, codex=self.config.codex).handle(
            conn, event
        )
        content = ApiVacancyContent(application_url=url, text=text, fetched_at=NOW, notify=notify)
        accept_content(conn, content, self.config.profiles, self.config.codex, NOW)

    def test_prompt_budget_packs_small_jobs_and_isolates_a_large_one(self):
        from job_watcher.matcher.semantic import build_prompt
        from job_watcher.matcher.semantic_repository import claim_batch

        long_text = "C++ systems engineer. " + "Long requirements. " * 120
        short_texts = ("C++ storage role", "C++ networking role")

        def size(texts):
            return len(
                build_prompt(
                    [{"id": str(uuid4()), "text": text} for text in texts], self.config.profiles
                )
            )

        batch_cap, single_cap = size(short_texts) + 10, size([long_text]) + 10
        config = self.config.model_copy(
            update={
                "codex": self.config.codex.model_copy(
                    update={
                        "max_input_characters": batch_cap,
                        "max_single_input_characters": single_cap,
                        "flush_seconds": 0,
                    }
                )
            }
        )
        with self.role_connection("matcher") as conn:
            for index, text in enumerate((long_text, *short_texts), 1):
                self.seed(conn, index, text=text)
            conn.execute(
                "UPDATE codex_jobs SET created_at=%s WHERE text_body=%s",
                (NOW - timedelta(seconds=1), long_text),
            )
            first = claim_batch(conn, config, NOW)
            second = claim_batch(conn, config, NOW)
            self.assertEqual([item["text"] for item in first["items"]], [long_text])
            self.assertCountEqual([item["text"] for item in second["items"]], short_texts)
            for batch, limit in ((first, single_cap), (second, batch_cap)):
                self.assertLessEqual(
                    len(build_prompt(batch["items"], config.profiles, max_characters=limit)), limit
                )

    def test_unfittable_single_job_keeps_its_text_and_resumes_after_limit_change(self):
        from job_watcher.matcher.semantic import build_prompt
        from job_watcher.matcher.semantic_repository import (
            claim_batch,
            matcher_ready,
            semantic_status,
        )

        text = "C++ systems engineer. " + "Long requirements. " * 120
        nominal = len(build_prompt([{"id": str(uuid4()), "text": text}], self.config.profiles))
        options = self.config.codex.model_copy(
            update={
                "max_input_characters": nominal - 10,
                "flush_seconds": 0,
            }
        )
        config = self.config.model_copy(update={"codex": options})
        with self.role_connection("matcher") as conn:
            self.seed(conn, text=text)
            self.assertIsNone(claim_batch(conn, config, NOW))
            state, saved, attempts, required = conn.execute(
                "SELECT state,text_body,attempts,minimum_input_characters FROM codex_jobs JOIN current_content_jobs USING(job_id)"
            ).fetchone()
            self.assertEqual((state, saved, attempts, required), ("pending", text, 0, nominal))
            self.assertEqual(semantic_status(conn, options, NOW)["input_budget_blocked"], 1)
            self.assertFalse(matcher_ready(conn, config, NOW))
            expanded = config.model_copy(
                update={
                    "codex": options.model_copy(
                        update={
                            "max_single_input_characters": nominal,
                        }
                    )
                }
            )
            self.assertTrue(matcher_ready(conn, expanded, NOW))
            self.assertEqual(claim_batch(conn, expanded, NOW)["items"][0]["text"], text)
            self.assertEqual(semantic_status(conn, expanded.codex, NOW)["input_budget_blocked"], 0)

    def test_sparse_batch_waits_ten_minutes_and_full_batch_flushes(self):
        from job_watcher.matcher.semantic_repository import claim_batch

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            self.assertIsNone(claim_batch(conn, self.config, NOW))
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            self.assertEqual(len(batch["items"]), 1)
        with self.role_connection("matcher") as conn:
            for n in range(2, 7):
                self.seed(conn, n, text=f"C++ job {n}")
            batch = claim_batch(conn, self.config, NOW)
            self.assertEqual(len(batch["items"]), 5)

    def test_partial_success_is_cached_and_only_failed_item_retries(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            self.seed(conn, 2, text="Another C++ job")
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            first, second = batch["items"]
            response = {"items": [answer(first["id"]), answer(second["id"], profiles=[])]}
            result = complete_batch(
                conn,
                self.config,
                batch["token"],
                response,
                {"input_tokens": 100},
                NOW + timedelta(seconds=601),
            )
            self.assertEqual(result["completed"], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_cache").fetchone()[0], 1)
            code, detail = conn.execute(
                "SELECT last_error_code,last_error_detail FROM codex_jobs WHERE job_id=%s",
                (second["id"],),
            ).fetchone()
            self.assertEqual(code, "codex_invalid_result")
            self.assertRegex(detail, r"^[a-z][a-z0-9_]{0,99}$")
            # A rejected result does not pause Codex.
            self.assertIsNone(conn.execute("SELECT next_attempt_at FROM codex_state").fetchone()[0])
            retry = claim_batch(conn, self.config, NOW + timedelta(seconds=700))
            self.assertEqual([x["id"] for x in retry["items"]], [second["id"]])
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.evaluated'"
                ).fetchone()[0],
                1,
            )

    def test_repeated_structural_rejection_fails_early_and_keeps_the_answer(self):
        from unittest.mock import patch

        from job_watcher.matcher import semantic_repository
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch

        with (
            self.role_connection("matcher") as conn,
            patch.object(semantic_repository, "REJECTED_RESPONSE_ROWS", 1),
        ):
            self.seed(conn)
            start = NOW + timedelta(seconds=600)
            first = claim_batch(conn, self.config, start)
            job = first["items"][0]["id"]
            empty = {"items": [answer(job, profiles=[])]}
            complete_batch(conn, self.config, first["token"], empty, {"output_tokens": 60}, start)
            state, detail = conn.execute(
                "SELECT state,last_error_detail FROM codex_jobs WHERE job_id=%s", (job,)
            ).fetchone()
            self.assertEqual((state, detail), ("pending", "missing_or_duplicated_semantic_profile"))
            stored = conn.execute(
                "SELECT token,details,profile_versions,response,truncated "
                "FROM codex_rejected_responses"
            ).fetchall()
            self.assertEqual(len(stored), 1)
            self.assertEqual(str(stored[0][0]), first["token"])
            self.assertEqual(stored[0][1], {job: "missing_or_duplicated_semantic_profile"})
            self.assertEqual(
                stored[0][2], {p.id: p.version for p in self.config.profiles if p.enabled}
            )
            self.assertEqual(json.loads(stored[0][3]), empty)
            self.assertFalse(stored[0][4])
            later = start + timedelta(minutes=1)
            second = claim_batch(conn, self.config, later)
            self.assertEqual([x["id"] for x in second["items"]], [job])
            complete_batch(conn, self.config, second["token"], empty, {}, later)
            # The identical structural rejection is not retried up to max_attempts.
            self.assertEqual(
                conn.execute(
                    "SELECT state,attempts FROM codex_jobs WHERE job_id=%s", (job,)
                ).fetchone(),
                ("failed", 2),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='processing.failed'"
                ).fetchone()[0],
                1,
            )
            # Retention keeps only the newest rejected answer here.
            self.assertEqual(
                [str(r[0]) for r in conn.execute("SELECT token FROM codex_rejected_responses")],
                [second["token"]],
            )

    def test_content_rejection_keeps_the_normal_retry_policy(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            when = NOW + timedelta(seconds=600)
            for attempt in range(2):
                batch = claim_batch(conn, self.config, when)
                job = batch["items"][0]["id"]
                wrong = answer(job)
                wrong["profiles"][0]["criteria"][0]["evidence"] = "not in the vacancy"
                complete_batch(conn, self.config, batch["token"], {"items": [wrong]}, {}, when)
                when += timedelta(hours=2)
            row = conn.execute(
                "SELECT state,last_error_detail FROM codex_jobs WHERE job_id=%s", (job,)
            ).fetchone()
            self.assertEqual(row, ("pending", "unverified_semantic_evidence"))
            self.assertIsNone(conn.execute("SELECT next_attempt_at FROM codex_state").fetchone()[0])

    def test_expired_lease_fences_old_worker_and_recovers(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            retry = claim_batch(conn, self.config, NOW + timedelta(seconds=901))
            self.assertNotEqual(batch["token"], retry["token"])
            result = complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                NOW + timedelta(seconds=902),
            )
            self.assertEqual(result["completed"], 0)

    def test_content_edit_supersedes_in_flight_result(self):
        from job_watcher.matcher.semantic_repository import (
            claim_batch,
            complete_batch,
            accept_content,
        )

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            accept_content(
                conn,
                ApiVacancyContent(
                    application_url="https://hirify.me/jobs/1-systems-engineer",
                    text="C++ job with new restrictions.",
                    fetched_at=NOW + timedelta(seconds=601),
                ),
                self.config.profiles,
                self.config.codex,
                NOW + timedelta(seconds=601),
            )
            result = complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                NOW + timedelta(seconds=602),
            )
            self.assertEqual(result["completed"], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 0)

    def test_restart_and_duplicate_content_reuse_result_without_new_request(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch, sync_jobs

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
        with self.role_connection("matcher") as conn:
            sync_jobs(conn, self.config, NOW + timedelta(seconds=700))
            self.assertIsNone(claim_batch(conn, self.config, NOW + timedelta(seconds=1300)))
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 1)

    def test_quota_retains_pending_work_and_daily_budget_stops_claims(self):
        from job_watcher.matcher.semantic_repository import (
            claim_batch,
            complete_batch,
            semantic_status,
        )

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            complete_batch(
                conn,
                self.config,
                batch["token"],
                None,
                {},
                NOW + timedelta(seconds=601),
                error="codex_quota",
            )
            self.assertIsNone(claim_batch(conn, self.config, NOW + timedelta(seconds=700)))
            status = semantic_status(conn, self.config.codex, NOW + timedelta(seconds=700))
            self.assertEqual(status["last_error_code"], "codex_quota")
            self.assertEqual(status["states"]["pending"], 1)

    def test_api_event_is_accepted_but_raw_telegram_marker_never_queues(self):
        from job_watcher.infrastructure.inbox import persist_input
        from job_watcher.contracts.events import encode_event

        with self.role_connection("matcher") as conn:
            pub = PublicationV2.model_validate_json(
                json.dumps(live_publication_data(text="Hirify description: C++"))
            )
            event = EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=pub,
            )
            LiveMatcherProcessor(self.config.profiles, scored=True, codex=self.config.codex).handle(
                conn, event
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM codex_jobs WHERE state!='waiting_content'"
                ).fetchone()[0],
                0,
            )
            ready = EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=ApiVacancyContent(
                    application_url="https://hirify.me/jobs/1-job", text="C++", fetched_at=NOW
                ),
            )
            persist_input(conn, "matcher", "vacancy.content.ready", encode_event(ready))
            self.assertEqual(conn.execute("SELECT count(*) FROM quarantine").fetchone()[0], 0)

    def test_shared_content_cache_and_content_reversion_never_need_new_inference(self):
        from job_watcher.matcher.semantic_repository import (
            claim_batch,
            complete_batch,
            accept_content,
            sync_jobs,
        )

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
            self.seed(conn, 2)
            sync_jobs(conn, self.config, NOW + timedelta(seconds=602))
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='succeeded'").fetchone()[
                    0
                ],
                2,
            )
            self.assertIsNone(claim_batch(conn, self.config, NOW + timedelta(seconds=1300)))
            content = ApiVacancyContent(
                application_url="https://hirify.me/jobs/1-systems-engineer",
                text="C++ changed job",
                fetched_at=NOW + timedelta(seconds=603),
            )
            accept_content(
                conn, content, self.config.profiles, self.config.codex, NOW + timedelta(seconds=603)
            )
            changed = claim_batch(conn, self.config, NOW + timedelta(seconds=1300))
            value = answer(changed["items"][0]["id"])
            value["profiles"][0]["score"] = "0.50"
            complete_batch(
                conn,
                self.config,
                changed["token"],
                {"items": [value]},
                {"input_tokens": 100},
                NOW + timedelta(seconds=1301),
            )
            old = content.model_copy(
                update={
                    "text": "Build C++ systems remotely.",
                    "fetched_at": NOW + timedelta(seconds=1302),
                }
            )
            accept_content(
                conn, old, self.config.profiles, self.config.codex, NOW + timedelta(seconds=1302)
            )
            from job_watcher.matcher.feed import list_feed

            scores = [card["score"] for card in list_feed(conn)["items"]]
            self.assertEqual(scores, ["0.90", "0.90"])

    def test_description_preview_reaches_bot_and_marks_requested_monitor_dirty(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch
        from job_watcher.contracts.events import decode_event
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor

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
            body = bytes(
                conn.execute(
                    "SELECT body FROM outbox WHERE routing_key='vacancy.evaluated'"
                ).fetchone()[0]
            )
        event = decode_event(body, "vacancy.evaluated")
        with self.role_connection("telegram_bot") as conn:
            LiveNotificationProcessor(make_live_settings(self, "telegram_bot").config).handle(
                conn, event
            )
            self.assertEqual(
                conn.execute("SELECT payload_schema_version FROM evaluations").fetchone()[0], 8
            )

    def test_disabled_daily_caps_allow_matching_after_large_usage_but_keep_quota_gate(self):
        from job_watcher.matcher.semantic_repository import (
            claim_batch,
            matcher_ready,
            complete_batch,
        )

        config = self.config.model_copy(
            update={
                "codex": self.config.codex.model_copy(
                    update={"daily_batch_limit": None, "daily_token_budget": None}
                )
            }
        )
        now = NOW + timedelta(seconds=600)
        with self.role_connection("matcher") as conn:
            self.seed(conn)
            conn.execute(
                "INSERT INTO codex_batches(token,started_at,item_count,reserved_tokens) SELECT md5(n::text)::uuid,%s,1,2000000 FROM generate_series(1,60) n",
                (NOW,),
            )
            self.assertTrue(matcher_ready(conn, config, now))
            claim = claim_batch(conn, config, now)
            self.assertIsNotNone(claim)
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 61)
            complete_batch(conn, config, claim["token"], None, {}, now, error="codex_quota")
            self.assertFalse(matcher_ready(conn, config, now + timedelta(seconds=1)))
            self.assertIsNone(claim_batch(conn, config, now + timedelta(seconds=1)))

    def test_daily_batch_budget_keeps_new_jobs_pending(self):
        from job_watcher.matcher.semantic_repository import (
            claim_batch,
            complete_batch,
            semantic_status,
        )

        config = self.config.model_copy(
            update={"codex": self.config.codex.model_copy(update={"daily_batch_limit": 1})}
        )
        with self.role_connection("matcher") as conn:
            self.seed(conn)
            batch = claim_batch(conn, config, NOW + timedelta(seconds=600))
            complete_batch(
                conn,
                config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {"input_tokens": 100},
                NOW + timedelta(seconds=601),
            )
            self.seed(conn, 2, text="C++ different job")
            self.assertIsNone(claim_batch(conn, config, NOW + timedelta(seconds=1300)))
            self.assertEqual(
                semantic_status(conn, config.codex, NOW + timedelta(seconds=1300))[
                    "last_error_code"
                ],
                "codex_daily_budget",
            )

    def test_url_edit_invalidates_old_in_flight_job_until_new_api_content(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch
        from job_watcher.matcher.feed import list_feed

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            pub = PublicationV2.model_validate_json(
                json.dumps(
                    live_publication_data(
                        external_id="1",
                        source_revision=2,
                        application_url="https://hirify.me/jobs/999-new-job",
                        text="New teaser",
                    )
                )
            )
            LiveMatcherProcessor(self.config.profiles, scored=True, codex=self.config.codex).handle(
                conn,
                EventEnvelopeV2(
                    event_id=uuid4(),
                    schema_version=2,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=pub,
                ),
            )
            result = complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {"input_tokens": 100},
                NOW + timedelta(seconds=601),
            )
            self.assertEqual(result["completed"], 0)
            self.assertEqual(list_feed(conn)["items"][0]["state"], "waiting_content")

    def test_profile_recheck_queues_semantic_work_without_legacy_score(self):
        from job_watcher.matcher.live_processor import recheck_profile

        with self.role_connection("matcher") as conn:
            self.seed(conn)
            recheck_profile(
                conn,
                self.config.profiles,
                self.config.profiles[0].id,
                100,
                None,
                scored=True,
                codex=self.config.codex,
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 0)

    def test_cached_notification_upgrade_emits_once_without_model_work(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch, sync_jobs
        from job_watcher.matcher.live_processor import recheck_profile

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
            for _ in range(2):
                recheck_profile(
                    conn,
                    self.config.profiles,
                    self.config.profiles[0].id,
                    100,
                    None,
                    notify=True,
                    scored=True,
                    codex=self.config.codex,
                )
                sync_jobs(conn, self.config, NOW + timedelta(seconds=602))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.evaluated'"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 1)

    def test_repeated_worker_crash_reaches_error_queue_after_attempt_limit(self):
        from job_watcher.matcher.semantic_repository import claim_batch

        config = self.config.model_copy(
            update={"codex": self.config.codex.model_copy(update={"max_attempts": 1})}
        )
        with self.role_connection("matcher") as conn:
            self.seed(conn)
            self.assertIsNotNone(claim_batch(conn, config, NOW + timedelta(seconds=600)))
            self.assertIsNone(claim_batch(conn, config, NOW + timedelta(seconds=901)))
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='failed'").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='processing.failed'"
                ).fetchone()[0],
                1,
            )

    def test_publication_metadata_refresh_reuses_semantic_result(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch

        with self.role_connection("matcher") as conn:
            self.seed(conn, notify=True)
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {"input_tokens": 100},
                NOW + timedelta(seconds=601),
            )
            pub = PublicationV2.model_validate_json(
                json.dumps(
                    live_publication_data(
                        external_id="1",
                        source_revision=2,
                        application_url="https://hirify.me/jobs/1-systems-engineer",
                        publication_url="https://t.me/example/updated",
                        text="Updated teaser",
                    )
                )
            )
            LiveMatcherProcessor(self.config.profiles, scored=True, codex=self.config.codex).handle(
                conn,
                EventEnvelopeV2(
                    event_id=uuid4(),
                    schema_version=2,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=pub,
                ),
            )
            payload = conn.execute(
                "SELECT payload FROM live_evaluations ORDER BY vacancy_version DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(payload["publication_urls"], ["https://t.me/example/updated"])
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_batches").fetchone()[0], 1)

    def test_timeout_retries_shrink_four_to_two_to_one_and_reserve_actual_size(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch
        from job_watcher.matcher.semantic import build_prompt

        self.config = self.config.model_copy(
            update={
                "codex": self.config.codex.model_copy(update={"batch_size": 4, "max_attempts": 4})
            }
        )
        with self.role_connection("matcher") as conn:
            for n in range(1, 5):
                self.seed(conn, n, text=f"C++ synthetic systems role {n}")
            first = claim_batch(conn, self.config, NOW)
            self.assertEqual(len(first["items"]), 4)
            complete_batch(
                conn,
                self.config,
                first["token"],
                {},
                {},
                NOW + timedelta(seconds=1),
                error="codex_timeout",
            )
            oldest_retry = conn.execute(
                "SELECT job_id FROM codex_jobs WHERE state='pending' ORDER BY created_at,job_id LIMIT 1"
            ).fetchone()[0]
            # Fresh work sorted before retries must not defer the oldest retry.
            self.seed(conn, 5, text="Fresh C++ synthetic systems role")
            conn.execute(
                "UPDATE codex_jobs SET created_at=%s WHERE attempts=0",
                (NOW - timedelta(minutes=1),),
            )
            second = claim_batch(conn, self.config, NOW + timedelta(seconds=31))
            self.assertEqual(len(second["items"]), 2)
            self.assertEqual(second["items"][0]["id"], str(oldest_retry))
            reserved = conn.execute(
                "SELECT item_count,reserved_tokens FROM codex_batches WHERE token=%s",
                (second["token"],),
            ).fetchone()
            self.assertEqual(
                reserved,
                (
                    2,
                    len(build_prompt(second["items"], self.config.profiles).encode()) // 2
                    + 2000
                    + 2 * 500,
                ),
            )
            complete_batch(
                conn,
                self.config,
                second["token"],
                {},
                {},
                NOW + timedelta(seconds=32),
                error="codex_timeout",
            )
            third = claim_batch(conn, self.config, NOW + timedelta(seconds=92))
            self.assertEqual(len(third["items"]), 1)
            self.assertEqual(third["items"][0]["id"], str(oldest_retry))
            self.assertEqual(third["options"]["batch_size"], 4)
